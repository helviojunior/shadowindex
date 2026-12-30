from fastapi import FastAPI, APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, desc, update
from pydantic import BaseModel, Field, model_validator
from typing import List, Optional, Any
from datetime import datetime, timezone
import logging
import os
import json
import time
from pathlib import Path
from dotenv import load_dotenv

# Setup logger for this module
logger = logging.getLogger(__name__)

# Importar magic com fallback se não disponível
try:
    import magic
    MAGIC_AVAILABLE = True
except ImportError:
    MAGIC_AVAILABLE = False
    logging.info("libmagic não instalado - mimetype será detectado por extensão")

from database import (
    init_db, get_db, get_db_readonly,
    Credential, DatabaseConnection, ProxyServer, SoapApiUrl, SoapCache, AppConfig,
    Server, ServerShare, DownloadedFile, ServerItem, SqlPreset, SqlQueryHistory, DatabaseType,
    FileVersion, PfxPassword, DownloadJob, AppSettings, PluginInstance, GitleaksFinding, ScanPool
)
from soap_service import SoapService, get_default_soap_service
import uuid
from storage_utils import (
    save_downloaded_file,
    get_server_storage_stats,
    format_size,
    sanitize_path_component,
    calculate_sha1_from_base64,
    json_serial
)

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# Regex para validar IPv4
import re
import ipaddress
IPV4_REGEX = re.compile(r'^(\d{1,3}\.){3}\d{1,3}$')

def is_valid_ipv4(ip: str) -> bool:
    """Verifica se é um endereço IPv4 válido"""
    if not ip or not IPV4_REGEX.match(ip):
        return False
    parts = ip.split('.')
    return all(0 <= int(part) <= 255 for part in parts)

def extract_ipv4_from_resolve_result(result: str) -> Optional[str]:
    """
    Extrai o primeiro endereço IPv4 válido do resultado da operação Resolve.
    Prioriza IPv4 sobre IPv6.
    
    Args:
        result: String contendo IPs (pode ser XML ou texto simples, separados por vírgula)
    
    Returns:
        O primeiro IPv4 válido encontrado, ou None se não houver
    """
    if not result or not result.strip():
        return None
    
    result = result.strip()
    
    # Se for XML, extrair o conteúdo de texto
    if result.startswith('<'):
        try:
            # Extrair texto de dentro de tags XML usando regex simples
            # Remove todas as tags XML e pega o conteúdo
            text_content = re.sub(r'<[^>]+>', '', result).strip()
            result = text_content
        except Exception:
            pass
    
    # Dividir por vírgula e buscar IPs
    candidates = [ip.strip() for ip in result.split(',') if ip.strip()]
    
    # Primeiro, procurar por IPv4 válido
    for candidate in candidates:
        if is_valid_ipv4(candidate):
            return candidate
    
    # Se não encontrou IPv4, retornar o primeiro candidato (pode ser IPv6 ou hostname)
    return candidates[0] if candidates else None

# Função auxiliar para calcular mimetype
def get_file_mimetype(file_path: str) -> Optional[str]:
    """Calcula o mimetype de um arquivo usando libmagic ou por extensão"""
    if MAGIC_AVAILABLE:
        try:
            mime = magic.Magic(mime=True)
            return mime.from_file(file_path)
        except Exception as e:
            logging.warning(f"Erro ao calcular mimetype com libmagic: {e}")
    
    # Fallback: detectar por extensão
    import mimetypes
    mime_type, _ = mimetypes.guess_type(file_path)
    return mime_type


def parse_exec4_directory_listing(xml_result: str) -> List[dict]:
    """
    Parseia o resultado XML do Exec4 (listagem de diretório).
    Retorna lista de dicts com: type, name, size, modified_at, fullPath
    """
    import xml.etree.ElementTree as ET
    
    items = []
    if not xml_result or not xml_result.strip():
        return items
    
    try:
        root = ET.fromstring(xml_result)
        
        for result_elem in root.findall(".//Result"):
            # Verificar se é um erro de acesso negado
            message_elem = result_elem.find("message")
            if message_elem is not None and message_elem.text:
                msg_text = message_elem.text.lower()
                if "access" in msg_text and "denied" in msg_text:
                    continue
            
            item_type = result_elem.find("type")
            name = result_elem.find("name")
            length = result_elem.find("length")
            lastwritetime = result_elem.find("lastwritetime")
            fullname = result_elem.find("fullname")
            
            if name is not None and name.text:
                # Parsear o size como número
                size_value = 0
                if length is not None and length.text:
                    try:
                        size_value = int(length.text)
                    except (ValueError, TypeError):
                        size_value = 0
                
                item = {
                    "type": item_type.text if item_type is not None and item_type.text else "Unknown",
                    "name": name.text,
                    "size": size_value,
                    "modified_at": lastwritetime.text if lastwritetime is not None and lastwritetime.text else "",
                    "fullPath": fullname.text if fullname is not None and fullname.text else ""
                }
                items.append(item)
    except ET.ParseError as e:
        logging.warning(f"Erro ao parsear XML do Exec4: {e}")
    
    return items


# Create the main app
app = FastAPI(title="ShadowIndex API")

# Global exception handler for 500 errors
from fastapi import Request
from fastapi.responses import JSONResponse
import traceback

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """
    Handler global para exceções não tratadas.
    Retorna JSON com detalhes do erro e loga o stack trace completo.
    """
    error_id = str(uuid.uuid4())[:8]
    stack_trace = traceback.format_exc()
    
    # Log completo do erro com stack trace
    logger.error(
        f"[{error_id}] Unhandled exception at {request.method} {request.url.path}:\n"
        f"Error: {type(exc).__name__}: {str(exc)}\n"
        f"Stack trace:\n{stack_trace}"
    )
    
    # Resposta JSON com informações do erro
    return JSONResponse(
        status_code=500,
        content={
            "error": "internal_server_error",
            "error_id": error_id,
            "message": str(exc),
            "type": type(exc).__name__,
            "path": request.url.path,
            "method": request.method
        }
    )

# WebSocket endpoint
from websocket_manager import get_websocket_manager

@app.websocket("/api/ws")
async def websocket_endpoint(websocket: WebSocket):
    """WebSocket endpoint para atualizações em tempo real"""
    ws_manager = get_websocket_manager()
    await ws_manager.connect(websocket)
    try:
        while True:
            # Mantém a conexão aberta, aguardando mensagens do cliente (ping/pong)
            data = await websocket.receive_text()
            # Se receber "ping", responde com "pong"
            if data == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        await ws_manager.disconnect(websocket)
    except Exception as e:
        logging.warning(f"WebSocket error: {e}")
        await ws_manager.disconnect(websocket)

# Create router with /api prefix
api_router = APIRouter(prefix="/api")

# Pydantic Models
# Credential type enum
CREDENTIAL_TYPES = ["user_password", "kerberos", "token", "ssh_key", "anonymous", "aws"]

class CredentialCreate(BaseModel):
    name: Optional[str] = None
    credential_type: str = "user_password"  # user_password, kerberos, token, ssh_key, anonymous
    # For user_password type
    domain: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ntlm_hash: Optional[str] = None
    # For kerberos type (ccache ticket)
    kerberos_ccache: Optional[str] = None  # Base64 do arquivo ccache
    kdc_host: Optional[str] = None
    # For token type
    token: Optional[str] = None
    token_type: Optional[str] = None  # bearer, api_key, etc.
    # For ssh_key type
    ssh_private_key: Optional[str] = None
    ssh_passphrase: Optional[str] = None
    ssh_public_key: Optional[str] = None
    # For aws type (Amazon S3 and compatibles)
    aws_access_key_id: Optional[str] = None
    aws_secret_access_key: Optional[str] = None

    @model_validator(mode='after')
    def validate_credential(self):
        if self.credential_type not in CREDENTIAL_TYPES:
            raise ValueError(f'Tipo de credencial inválido. Use: {", ".join(CREDENTIAL_TYPES)}')

        if self.credential_type == "user_password":
            if not self.username:
                raise ValueError('Usuário é obrigatório para credencial tipo user_password')
            if not self.password and not self.ntlm_hash:
                raise ValueError('É obrigatório informar uma senha OU um hash NTLM')
        elif self.credential_type == "kerberos":
            if not self.kerberos_ccache:
                raise ValueError('É obrigatório informar o arquivo ccache para credencial tipo kerberos')
        elif self.credential_type == "token":
            if not self.token:
                raise ValueError('Token é obrigatório para credencial tipo token')
        elif self.credential_type == "ssh_key":
            if not self.ssh_private_key:
                raise ValueError('Chave SSH privada é obrigatória para credencial tipo ssh_key')
        elif self.credential_type == "anonymous":
            # Anonymous credential carries no secret - used for anonymous/null SMB sessions
            pass
        elif self.credential_type == "aws":
            if not self.aws_access_key_id or not self.aws_secret_access_key:
                raise ValueError('Access Key ID e Secret Access Key são obrigatórios para credencial tipo aws')
        return self

class CredentialUpdate(BaseModel):
    name: Optional[str] = None
    credential_type: Optional[str] = None
    domain: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ntlm_hash: Optional[str] = None
    kerberos_ccache: Optional[str] = None
    kdc_host: Optional[str] = None
    token: Optional[str] = None
    token_type: Optional[str] = None
    ssh_private_key: Optional[str] = None
    ssh_passphrase: Optional[str] = None
    ssh_public_key: Optional[str] = None
    aws_access_key_id: Optional[str] = None
    aws_secret_access_key: Optional[str] = None

class CredentialResponse(BaseModel):
    id: int
    name: Optional[str] = None
    credential_type: str = "user_password"
    domain: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    ntlm_hash: Optional[str] = None
    kerberos_ccache: Optional[str] = None
    kdc_host: Optional[str] = None
    kerberos_expires_at: Optional[datetime] = None
    kerberos_expired: Optional[bool] = None
    token: Optional[str] = None
    token_type: Optional[str] = None
    ssh_private_key: Optional[str] = None
    ssh_passphrase: Optional[str] = None
    ssh_public_key: Optional[str] = None
    aws_access_key_id: Optional[str] = None
    aws_secret_access_key: Optional[str] = None
    aws_account_info: Optional[str] = None  # JSON (string) com dados da conta coletados na verificação
    verified: bool = False
    last_verified_at: Optional[datetime] = None
    verification_error: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None


# Database Type Models
class DatabaseTypeResponse(BaseModel):
    id: int
    name: str
    code: str
    color: Optional[str] = None
    created_at: datetime


class DatabaseConnectionCreate(BaseModel):
    name: str
    db_type_id: Optional[int] = None
    connection_string: str
    plugin_instance_id: Optional[int] = None
    plugin_type: Optional[str] = "soap_api"  # Deprecated
    plugin_config: Optional[dict] = None  # Deprecated

class BuildConnectionStringRequest(BaseModel):
    """Campos estruturados para montar a connection string (ADO/.NET)."""
    db_type_id: Optional[int] = None
    db_type_code: Optional[str] = None
    host: Optional[str] = None
    port: Optional[int] = None
    database: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    options: Optional[dict] = None  # extras por tipo (ex.: trust_server_certificate, extra)


class BuildConnectionStringResponse(BaseModel):
    connection_string: str
    db_type_code: Optional[str] = None


class DatabaseConnectionResponse(BaseModel):
    id: int
    name: str
    db_type_id: Optional[int] = None
    db_type_name: Optional[str] = None
    db_type_code: Optional[str] = None
    db_type_color: Optional[str] = None
    connection_string: str
    verified: bool = False
    last_verified_at: Optional[datetime] = None
    created_at: datetime
    plugin_instance_id: Optional[int] = None
    plugin_type: Optional[str] = "soap_api"  # Deprecated
    plugin_config: Optional[dict] = None  # Deprecated


# SQL Presets Models
class SqlPresetCreate(BaseModel):
    db_type_id: Optional[int] = None
    name: str
    query: str
    description: Optional[str] = None

class SqlPresetUpdate(BaseModel):
    db_type_id: Optional[int] = None
    name: Optional[str] = None
    query: Optional[str] = None
    description: Optional[str] = None

class SqlPresetResponse(BaseModel):
    id: int
    db_type_id: Optional[int] = None
    db_type_name: Optional[str] = None
    db_type_code: Optional[str] = None
    name: str
    query: str
    description: Optional[str]
    created_at: datetime
    updated_at: datetime


# SQL Query History Models
class SqlQueryHistoryResponse(BaseModel):
    id: int
    connection_id: int
    connection_name: str
    query: str
    result: Optional[str]
    success: bool
    error_message: Optional[str]
    execution_time_ms: Optional[int]
    executed_at: datetime


# SQL Execution Models
class SqlExecuteRequest(BaseModel):
    connection_id: int
    query: str

class SqlExecuteResponse(BaseModel):
    success: bool
    columns: Optional[List[str]] = None
    rows: Optional[List[List[Any]]] = None
    row_count: int = 0
    execution_time_ms: int = 0
    error_message: Optional[str] = None

class ProxyServerCreate(BaseModel):
    name: str
    ip: str
    port: int
    proxy_type: Optional[str] = "http"  # "http" or "socks5"
    credential_id: Optional[int] = None  # FK para Credential
    dns_servers: Optional[str] = None  # IPs separados por vírgula
    username: Optional[str] = None  # Deprecated
    password: Optional[str] = None  # Deprecated

class ProxyServerUpdate(BaseModel):
    name: Optional[str] = None
    ip: Optional[str] = None
    port: Optional[int] = None
    proxy_type: Optional[str] = None
    credential_id: Optional[int] = None
    dns_servers: Optional[str] = None
    username: Optional[str] = None  # Deprecated
    password: Optional[str] = None  # Deprecated

class ProxyServerResponse(BaseModel):
    id: int
    name: str
    ip: str
    port: int
    proxy_type: Optional[str] = "http"
    credential_id: Optional[int] = None
    dns_servers: Optional[str] = None
    username: Optional[str] = None
    created_at: datetime


# ==================== Scan Pool Models ====================

class ScanPoolCreate(BaseModel):
    name: str
    simultaneous_scanners: Optional[int] = 3
    request_delay_min: Optional[int] = 100
    request_delay_max: Optional[int] = 500
    include_servers: Optional[str] = ""
    exclude_servers: Optional[str] = ""
    include_ips: Optional[str] = ""
    exclude_ips: Optional[str] = ""

class ScanPoolUpdate(BaseModel):
    name: Optional[str] = None
    simultaneous_scanners: Optional[int] = None
    request_delay_min: Optional[int] = None
    request_delay_max: Optional[int] = None
    include_servers: Optional[str] = None
    exclude_servers: Optional[str] = None
    include_ips: Optional[str] = None
    exclude_ips: Optional[str] = None

class ScanPoolResponse(BaseModel):
    id: int
    name: str
    simultaneous_scanners: int
    request_delay_min: int
    request_delay_max: int
    include_servers: Optional[str] = ""
    exclude_servers: Optional[str] = ""
    include_ips: Optional[str] = ""
    exclude_ips: Optional[str] = ""
    created_at: datetime
    updated_at: Optional[datetime] = None

# ==================== Plugin Instance Models ====================

class PluginInstanceCreate(BaseModel):
    name: str
    plugin_type: str  # "soap_api" ou "direct_interaction"
    description: Optional[str] = None
    config: Optional[dict] = None
    is_default: Optional[bool] = False
    proxy_id: Optional[int] = None

class PluginInstanceUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    config: Optional[dict] = None
    is_default: Optional[bool] = None
    is_active: Optional[bool] = None
    proxy_id: Optional[int] = None

class PluginInstanceResponse(BaseModel):
    id: int
    name: str
    plugin_type: str
    description: Optional[str] = None
    config: Optional[dict] = None
    is_default: bool
    is_active: bool
    proxy_id: Optional[int] = None
    created_at: datetime
    updated_at: datetime

# ==================== End Plugin Instance Models ====================


class SoapApiUrlCreate(BaseModel):
    name: str
    uri: str

class SoapApiUrlResponse(BaseModel):
    id: int
    name: str
    uri: str
    created_at: datetime

class SoapOperationRequest(BaseModel):
    operation: Optional[str] = None  # Opcional - cada endpoint já sabe a operação
    s1: Optional[str] = ""
    s2: Optional[str] = ""
    connStr: Optional[str] = None
    query: Optional[str] = None
    ignore_cache: bool = False
    server_id: Optional[int] = None  # Para rastrear operações por servidor
    plugin_instance_id: Optional[int] = None  # ID da instância do plugin a usar

class SoapOperationResponse(BaseModel):
    operation: str
    result: str
    from_cache: bool

class AppConfigUpdate(BaseModel):
    key: str
    value: str

class AppConfigResponse(BaseModel):
    id: int
    key: str
    value: str
    updated_at: datetime

class ServerCreate(BaseModel):
    name: str
    ip: str
    plugin_instance_id: Optional[int] = None
    plugin_type: Optional[str] = "soap_api"  # Deprecated
    plugin_config: Optional[dict] = None  # Deprecated

class ServerResponse(BaseModel):
    id: int
    guid: str
    name: str
    ip: str
    verified: bool
    favorite: bool = False
    is_checked: bool = False
    shares_count: int
    downloaded_files_count: int
    leaks_count: int = 0  # Quantidade de leaks encontrados
    risk_score: float = 0.0  # Índice de risco (0-100)
    access_denied_shares_count: int = 0  # Quantidade de shares com acesso negado
    discovered_items_count: int = 0  # Quantidade de arquivos/diretórios descobertos (ServerItems)
    last_verified_at: Optional[datetime]
    created_at: datetime
    is_unreachable: bool = False
    has_no_admin_shares: bool = False  # True se o servidor tem shares que não terminam em $ (ex: "Documents", "Public")
    plugin_instance_id: Optional[int] = None
    plugin_instance_name: Optional[str] = None  # Nome da instância do plugin
    plugin_type: Optional[str] = "soap_api"
    plugin_config: Optional[dict] = None
    deletion_state: Optional[str] = None  # None | pending | running | failed (exclusão async)

class ServerShareResponse(BaseModel):
    id: int
    server_guid: str
    share_name: str
    share_type: Optional[str]
    remark: Optional[str]
    access_denied: bool = False
    error_message: Optional[str] = None
    has_children: bool = False
    children_fetched: bool = False
    discovered_at: datetime

class DownloadedFileResponse(BaseModel):
    id: int
    server_guid: str
    share_name: str
    file_path: str
    sanitized_path: str
    file_size: Optional[int]
    sha1_hash: Optional[str] = None
    mimetype: Optional[str] = None
    downloaded_at: datetime

class FileVersionResponse(BaseModel):
    id: int
    version_number: int
    sha1_hash: str
    file_size: Optional[int]
    mimetype: Optional[str] = None
    is_current: bool
    created_at: datetime

# Routes
@api_router.get("/")
async def root():
    from version import APP_VERSION
    return {"message": "ShadowIndex API", "version": APP_VERSION}

# Credentials CRUD
def _autofill_kerberos_principal(data: dict) -> dict:
    """Para credenciais kerberos, preenche domínio/usuário a partir do ccache
    quando não informados (executado no momento do save)."""
    if data.get("credential_type") == "kerberos" and data.get("kerberos_ccache"):
        if not data.get("domain") or not data.get("username"):
            from kerberos_utils import get_ccache_principal
            cc_domain, cc_username = get_ccache_principal(data["kerberos_ccache"])
            if not data.get("domain") and cc_domain:
                data["domain"] = cc_domain
            if not data.get("username") and cc_username:
                data["username"] = cc_username
    return data


@api_router.post("/credentials", response_model=CredentialResponse)
async def create_credential(credential: CredentialCreate, db: AsyncSession = Depends(get_db)):
    data = _autofill_kerberos_principal(credential.model_dump())
    db_credential = Credential(**data)
    db.add(db_credential)
    await db.commit()
    await db.refresh(db_credential)
    return db_credential

@api_router.get("/credentials", response_model=List[CredentialResponse])
async def get_credentials(db: AsyncSession = Depends(get_db_readonly)):
    result = await db.execute(select(Credential))
    return result.scalars().all()


# Regras do gitleaks cujo segredo é usuário:senha (gera credencial user_password).
# Demais regras com segredo geram credencial 'token'.
_USER_PASSWORD_LEAK_RULES = {
    "curl-auth-user",
}


def _map_leak_to_credential(rule_id: str, secret: str):
    """Mapeia um leak (regra + segredo) para (credential_type, campos, nome genérico).

    - Regras usuário:senha (ex.: curl-auth-user) -> credencial 'user_password'.
    - Demais regras (gitlab-pat, aws-secret-access-key, generic-api-key, ...) -> 'token'.
    Retorna (None, None, None) quando não há segredo aproveitável.
    """
    rule = (rule_id or "").strip().lower()
    sec = (secret or "").strip()
    if not sec:
        return None, None, None

    is_user_pass = rule in _USER_PASSWORD_LEAK_RULES or (rule.startswith("curl-auth") and ":" in sec)
    if is_user_pass:
        if ":" in sec:
            username, password = sec.split(":", 1)
        else:
            username, password = "", sec
        username = username.strip()
        password = password.strip()
        if not password:
            return None, None, None
        name = f"{username or rule or 'leak'} (leak)"
        return "user_password", {"username": username or None, "password": password}, name

    # token: bearer p/ PATs/OAuth, api_key p/ o restante.
    token_type = "bearer" if any(k in rule for k in ("pat", "bearer", "oauth", "jwt")) else "api_key"
    name = f"{rule or 'token'} (leak)"
    return "token", {"token": sec, "token_type": token_type}, name


@api_router.post("/credentials/from-leak")
async def create_credential_from_leak(payload: dict, db: AsyncSession = Depends(get_db)):
    """Cria (ou localiza) uma credencial a partir de um leak do gitleaks.

    Verifica se já existe uma credencial com o MESMO segredo; se existir, retorna
    exists=True com o nome. Caso contrário cria com nome genérico e retorna o id
    para a tela de edição abrir."""
    rule_id = payload.get("rule_id") or payload.get("RuleID") or ""
    secret = payload.get("secret") or payload.get("Secret") or ""
    cred_type, fields, name = _map_leak_to_credential(rule_id, secret)
    if not cred_type:
        raise HTTPException(status_code=422, detail="Leak sem segredo aproveitável para credencial")

    # Deduplicação pelo valor do segredo.
    if cred_type == "token":
        q = select(Credential).where(
            Credential.credential_type == "token",
            Credential.token == fields["token"],
        )
    else:
        conds = [Credential.credential_type == "user_password",
                 Credential.password == fields["password"]]
        if fields.get("username") is None:
            conds.append(Credential.username.is_(None))
        else:
            conds.append(Credential.username == fields["username"])
        q = select(Credential).where(*conds)

    existing = (await db.execute(q)).scalars().first()
    if existing:
        return {"exists": True, "credential_id": existing.id,
                "name": existing.name or f"#{existing.id}", "credential_type": cred_type}

    cred = Credential(name=name, credential_type=cred_type, **fields)
    db.add(cred)
    await db.commit()
    await db.refresh(cred)
    return {"exists": False, "credential_id": cred.id, "name": name, "credential_type": cred_type}

@api_router.delete("/credentials/{credential_id}")
async def delete_credential(credential_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(Credential).where(Credential.id == credential_id))
    await db.commit()
    return {"message": "Credential deleted"}

@api_router.put("/credentials/{credential_id}", response_model=CredentialResponse)
async def update_credential(credential_id: int, credential: CredentialUpdate, db: AsyncSession = Depends(get_db)):
    # Verificar se a credencial existe
    result = await db.execute(select(Credential).where(Credential.id == credential_id))
    db_credential = result.scalar_one_or_none()
    
    if not db_credential:
        raise HTTPException(status_code=404, detail="Credencial não encontrada")
    
    # Atualizar campos
    update_data = credential.model_dump(exclude_unset=True)
    
    # Se estiver limpando tanto password quanto ntlm_hash, validar
    if update_data:
        new_password = update_data.get('password', db_credential.password)
        new_ntlm = update_data.get('ntlm_hash', db_credential.ntlm_hash)
        
        # Só validamos senha/NTLM para credenciais do tipo user_password
        effective_type = update_data.get('credential_type', db_credential.credential_type)
        # Se ambos estiverem sendo removidos explicitamente
        if effective_type == "user_password" and 'password' in update_data and 'ntlm_hash' in update_data:
            if not new_password and not new_ntlm:
                raise HTTPException(
                    status_code=400, 
                    detail="É obrigatório manter uma senha OU um hash NTLM"
                )
        
        for key, value in update_data.items():
            setattr(db_credential, key, value)

        # Kerberos: preenche domínio/usuário a partir do ccache quando ficarem vazios
        if db_credential.credential_type == "kerberos" and db_credential.kerberos_ccache:
            if not db_credential.domain or not db_credential.username:
                from kerberos_utils import get_ccache_principal
                cc_domain, cc_username = get_ccache_principal(db_credential.kerberos_ccache)
                if not db_credential.domain and cc_domain:
                    db_credential.domain = cc_domain
                if not db_credential.username and cc_username:
                    db_credential.username = cc_username

        db_credential.updated_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(db_credential)
    return db_credential


@api_router.get("/credentials/by-type/{credential_type}", response_model=List[CredentialResponse])
async def get_credentials_by_type(credential_type: str, db: AsyncSession = Depends(get_db_readonly)):
    """Get credentials filtered by type"""
    if credential_type not in CREDENTIAL_TYPES:
        raise HTTPException(status_code=400, detail=f"Tipo inválido. Use: {', '.join(CREDENTIAL_TYPES)}")
    
    result = await db.execute(
        select(Credential).where(Credential.credential_type == credential_type)
    )
    return result.scalars().all()


@api_router.post("/credentials/{credential_id}/verify")
async def mark_credential_verified(
    credential_id: int, 
    success: bool = True,
    error_message: Optional[str] = None,
    db: AsyncSession = Depends(get_db)
):
    """Mark credential as verified after successful use"""
    result = await db.execute(select(Credential).where(Credential.id == credential_id))
    db_credential = result.scalar_one_or_none()
    
    if not db_credential:
        raise HTTPException(status_code=404, detail="Credencial não encontrada")
    
    db_credential.verified = success
    db_credential.last_verified_at = datetime.now(timezone.utc)
    db_credential.verification_error = error_message if not success else None
    db_credential.updated_at = datetime.now(timezone.utc)
    
    await db.commit()
    await db.refresh(db_credential)
    
    return {
        "id": db_credential.id,
        "verified": db_credential.verified,
        "last_verified_at": db_credential.last_verified_at.isoformat() if db_credential.last_verified_at else None,
        "verification_error": db_credential.verification_error
    }


def _gather_aws_account_info(access_key: str, secret_key: str,
                             endpoint_url: Optional[str] = None,
                             region: Optional[str] = None,
                             path_style: bool = False,
                             verify_ssl: bool = True) -> dict:
    """
    Coleta o máximo de informações possível sobre a conta AWS atrelada à chave.

    Executa chamadas independentes (STS, IAM, S3) e tolera falhas parciais —
    serviços compatíveis (MinIO/etc.) normalmente só respondem a S3. Função
    bloqueante (boto3); chame via run_in_executor.
    """
    import boto3
    from botocore.config import Config as BotoConfig
    from botocore.exceptions import ClientError, BotoCoreError

    region = (region or "").strip() or "us-east-1"
    endpoint_url = (endpoint_url or "").strip() or None

    s3_config_kwargs = {"region_name": region, "signature_version": "s3v4"}
    if path_style:
        s3_config_kwargs["s3"] = {"addressing_style": "path"}

    session = boto3.session.Session(
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        region_name=region,
    )

    info: dict = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "endpoint": endpoint_url or "AWS S3",
        "region": region,
        "errors": {},
    }
    reachable = False

    # STS: identidade da conta (apenas AWS pública)
    try:
        sts = session.client("sts", verify=verify_ssl)
        ident = sts.get_caller_identity()
        info["account_id"] = ident.get("Account")
        info["arn"] = ident.get("Arn")
        info["user_id"] = ident.get("UserId")
        reachable = True
    except (ClientError, BotoCoreError, Exception) as e:
        info["errors"]["sts"] = str(e)

    # IAM: aliases da conta e dados do usuário (apenas AWS pública)
    try:
        iam = session.client("iam", verify=verify_ssl)
        try:
            aliases = iam.list_account_aliases().get("AccountAliases", [])
            info["account_aliases"] = aliases
            reachable = True
        except (ClientError, BotoCoreError) as e:
            info["errors"]["iam_aliases"] = str(e)
        try:
            user = iam.get_user().get("User", {})
            if user:
                info["iam_user"] = {
                    "user_name": user.get("UserName"),
                    "user_id": user.get("UserId"),
                    "arn": user.get("Arn"),
                    "create_date": user.get("CreateDate").isoformat() if user.get("CreateDate") else None,
                }
                reachable = True
        except (ClientError, BotoCoreError) as e:
            info["errors"]["iam_user"] = str(e)
    except (ClientError, BotoCoreError, Exception) as e:
        info["errors"]["iam"] = str(e)

    # S3: lista de buckets (AWS e compatíveis)
    try:
        s3 = session.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region,
            verify=verify_ssl,
            config=BotoConfig(**s3_config_kwargs),
        )
        resp = s3.list_buckets()
        buckets = []
        for b in resp.get("Buckets", []):
            created = b.get("CreationDate")
            buckets.append({
                "name": b.get("Name"),
                "creation_date": created.isoformat() if hasattr(created, "isoformat") else None,
            })
        info["buckets"] = buckets
        info["bucket_count"] = len(buckets)
        owner = resp.get("Owner") or {}
        if owner:
            info["owner"] = {"display_name": owner.get("DisplayName"), "id": owner.get("ID")}
        reachable = True
    except (ClientError, BotoCoreError, Exception) as e:
        info["errors"]["s3"] = str(e)

    info["reachable"] = reachable
    return info


@api_router.post("/credentials/{credential_id}/verify-aws")
async def verify_aws_credential(
    credential_id: int,
    payload: Optional[dict] = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Verifica uma credencial AWS e coleta todas as informações possíveis da conta
    (STS/IAM/S3), armazenando-as localmente (aws_account_info) para consulta
    offline. Aceita no corpo, opcionalmente: endpoint_url, region, path_style,
    verify_ssl (úteis para serviços S3-compatíveis).
    """
    result = await db.execute(select(Credential).where(Credential.id == credential_id))
    db_credential = result.scalar_one_or_none()
    if not db_credential:
        raise HTTPException(status_code=404, detail="Credencial não encontrada")
    if db_credential.credential_type != "aws":
        raise HTTPException(status_code=400, detail="Esta operação só é válida para credenciais do tipo AWS")
    if not db_credential.aws_access_key_id or not db_credential.aws_secret_access_key:
        raise HTTPException(status_code=400, detail="Credencial AWS incompleta (Access Key ID / Secret Access Key)")

    payload = payload or {}
    import asyncio
    loop = asyncio.get_event_loop()
    try:
        info = await loop.run_in_executor(
            None,
            lambda: _gather_aws_account_info(
                db_credential.aws_access_key_id,
                db_credential.aws_secret_access_key,
                endpoint_url=payload.get("endpoint_url"),
                region=payload.get("region"),
                path_style=bool(payload.get("path_style", False)),
                verify_ssl=payload.get("verify_ssl", True),
            ),
        )
    except Exception as e:
        logger.error(f"Erro ao verificar credencial AWS {credential_id}: {e}")
        raise HTTPException(status_code=500, detail=f"Erro ao verificar credencial: {str(e)}")

    success = bool(info.get("reachable"))
    db_credential.aws_account_info = json.dumps(info, ensure_ascii=False)
    db_credential.verified = success
    db_credential.last_verified_at = datetime.now(timezone.utc)
    if success:
        db_credential.verification_error = None
    else:
        # Resumo do(s) erro(s) para exibição
        errs = info.get("errors") or {}
        db_credential.verification_error = "; ".join(f"{k}: {v}" for k, v in errs.items())[:500] or "Credencial inacessível"
    db_credential.updated_at = datetime.now(timezone.utc)

    await db.commit()
    await db.refresh(db_credential)

    return {
        "id": db_credential.id,
        "verified": db_credential.verified,
        "last_verified_at": db_credential.last_verified_at.isoformat() if db_credential.last_verified_at else None,
        "verification_error": db_credential.verification_error,
        "account_info": info,
    }


# Database Types CRUD
@api_router.get("/db-types", response_model=List[DatabaseTypeResponse])
async def get_db_types(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(DatabaseType).order_by(DatabaseType.name))
    return result.scalars().all()


# Default ports por tipo de banco (code -> porta)
DB_DEFAULT_PORTS = {
    "mssql": 1433, "mysql": 3306, "mariadb": 3306, "postgres": 5432,
    "oracle": 1521, "mongodb": 27017,
}


def build_connection_string(code, host=None, port=None, database=None,
                            username=None, password=None, options=None):
    """Monta uma connection string no padrão ADO/.NET a partir de campos
    estruturados, conforme o tipo de banco (code)."""
    code = (code or "").lower().strip()
    options = options or {}
    host = (host or "").strip()
    database = (database or "").strip()
    username = (username or "").strip()
    password = password or ""
    if not port:
        port = DB_DEFAULT_PORTS.get(code)

    def join(pairs):
        return "".join(f"{k}={v};" for k, v in pairs if v not in (None, "", 0) or k in ("Password", "Pwd"))

    extra = (options.get("extra") or "").strip()

    if code == "mssql":
        server = f"{host},{port}" if port else host
        pairs = [("Server", server), ("Database", database),
                 ("User Id", username), ("Password", password)]
        if options.get("trust_server_certificate"):
            pairs.append(("TrustServerCertificate", "True"))
        if options.get("encrypt") is not None:
            pairs.append(("Encrypt", "True" if options.get("encrypt") else "False"))
        s = join(pairs)
    elif code in ("mysql", "mariadb"):
        s = join([("Server", host), ("Port", port), ("Database", database),
                  ("Uid", username), ("Pwd", password)])
    elif code == "postgres":
        s = join([("Host", host), ("Port", port), ("Database", database),
                  ("Username", username), ("Password", password)])
        if options.get("ssl_mode"):
            s += f"SSL Mode={options['ssl_mode']};"
    elif code == "oracle":
        ds = f"{host}:{port}/{database}" if port else f"{host}/{database}"
        s = join([("Data Source", ds), ("User Id", username), ("Password", password)])
    elif code == "sqlite":
        s = f"Data Source={database};"
    elif code == "mongodb":
        auth = f"{username}:{password}@" if username else ""
        db_part = f"/{database}" if database else ""
        s = f"mongodb://{auth}{host}:{port or 27017}{db_part}"
    else:
        # genérico (ADO comum)
        s = join([("Server", host), ("Port", port), ("Database", database),
                  ("User", username), ("Password", password)])

    if extra:
        if not s.endswith(";") and not s.startswith("mongodb://"):
            s += ";"
        s += extra if extra.endswith(";") or code == "mongodb" else extra + ";"
    return s


@api_router.post("/db-connections/build", response_model=BuildConnectionStringResponse)
async def build_db_connection_string(req: BuildConnectionStringRequest, db: AsyncSession = Depends(get_db)):
    """Monta a connection string (no backend) a partir de campos estruturados."""
    code = req.db_type_code
    if not code and req.db_type_id:
        res = await db.execute(select(DatabaseType).where(DatabaseType.id == req.db_type_id))
        dt = res.scalar_one_or_none()
        code = dt.code if dt else None
    cs = build_connection_string(
        code, host=req.host, port=req.port, database=req.database,
        username=req.username, password=req.password, options=req.options,
    )
    return {"connection_string": cs, "db_type_code": code}


# Database Connections CRUD
@api_router.post("/db-connections", response_model=DatabaseConnectionResponse)
async def create_db_connection(conn: DatabaseConnectionCreate, db: AsyncSession = Depends(get_db)):
    db_conn = DatabaseConnection(**conn.model_dump())
    db.add(db_conn)
    await db.commit()
    await db.refresh(db_conn)
    
    # Get type info
    db_type = None
    if db_conn.db_type_id:
        result = await db.execute(select(DatabaseType).where(DatabaseType.id == db_conn.db_type_id))
        db_type = result.scalar_one_or_none()
    
    return {
        **{c.name: getattr(db_conn, c.name) for c in db_conn.__table__.columns},
        "db_type_name": db_type.name if db_type else None,
        "db_type_code": db_type.code if db_type else None,
        "db_type_color": db_type.color if db_type else None,
    }

@api_router.get("/db-connections", response_model=List[DatabaseConnectionResponse])
async def get_db_connections(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(DatabaseConnection).order_by(DatabaseConnection.name))
    connections = result.scalars().all()
    
    # Get all types
    types_result = await db.execute(select(DatabaseType))
    types_map = {t.id: t for t in types_result.scalars().all()}
    
    response = []
    for conn in connections:
        db_type = types_map.get(conn.db_type_id) if conn.db_type_id else None
        response.append({
            **{c.name: getattr(conn, c.name) for c in conn.__table__.columns},
            "db_type_name": db_type.name if db_type else None,
            "db_type_code": db_type.code if db_type else None,
            "db_type_color": db_type.color if db_type else None,
        })
    
    return response

@api_router.delete("/db-connections/{conn_id}")
async def delete_db_connection(conn_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(DatabaseConnection).where(DatabaseConnection.id == conn_id))
    await db.commit()
    return {"message": "Database connection deleted"}

@api_router.put("/db-connections/{conn_id}", response_model=DatabaseConnectionResponse)
async def update_db_connection(conn_id: int, conn_data: DatabaseConnectionCreate, db: AsyncSession = Depends(get_db)):
    # Check if connection exists
    result = await db.execute(select(DatabaseConnection).where(DatabaseConnection.id == conn_id))
    existing = result.scalar_one_or_none()
    if not existing:
        raise HTTPException(status_code=404, detail="Connection not found")
    
    # Update fields
    existing.name = conn_data.name
    existing.connection_string = conn_data.connection_string
    existing.db_type_id = conn_data.db_type_id
    existing.plugin_instance_id = conn_data.plugin_instance_id
    # Reset verification status when connection string changes
    existing.verified = False
    existing.last_verified_at = None
    
    await db.commit()
    await db.refresh(existing)
    
    # Get type info
    db_type = None
    if existing.db_type_id:
        result = await db.execute(select(DatabaseType).where(DatabaseType.id == existing.db_type_id))
        db_type = result.scalar_one_or_none()
    
    return {
        **{c.name: getattr(existing, c.name) for c in existing.__table__.columns},
        "db_type_name": db_type.name if db_type else None,
        "db_type_code": db_type.code if db_type else None,
        "db_type_color": db_type.color if db_type else None,
    }

@api_router.get("/db-connections/{conn_id}", response_model=DatabaseConnectionResponse)
async def get_db_connection(conn_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(DatabaseConnection).where(DatabaseConnection.id == conn_id))
    conn = result.scalar_one_or_none()
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    
    # Get type info
    db_type = None
    if conn.db_type_id:
        result = await db.execute(select(DatabaseType).where(DatabaseType.id == conn.db_type_id))
        db_type = result.scalar_one_or_none()
    
    return {
        **{c.name: getattr(conn, c.name) for c in conn.__table__.columns},
        "db_type_name": db_type.name if db_type else None,
        "db_type_code": db_type.code if db_type else None,
        "db_type_color": db_type.color if db_type else None,
    }


# SQL Presets CRUD
@api_router.get("/sql-presets", response_model=List[SqlPresetResponse])
async def get_sql_presets(db_type_id: Optional[int] = None, db: AsyncSession = Depends(get_db)):
    query = select(SqlPreset).order_by(SqlPreset.name)
    
    # Filter by db_type_id if provided (include universal presets with null db_type_id)
    if db_type_id is not None:
        query = query.where((SqlPreset.db_type_id == db_type_id) | (SqlPreset.db_type_id.is_(None)))
    
    result = await db.execute(query)
    presets = result.scalars().all()
    
    # Get all types
    types_result = await db.execute(select(DatabaseType))
    types_map = {t.id: t for t in types_result.scalars().all()}
    
    response = []
    for preset in presets:
        db_type = types_map.get(preset.db_type_id) if preset.db_type_id else None
        response.append({
            **{c.name: getattr(preset, c.name) for c in preset.__table__.columns},
            "db_type_name": db_type.name if db_type else "Universal",
            "db_type_code": db_type.code if db_type else None,
        })
    
    return response

@api_router.post("/sql-presets", response_model=SqlPresetResponse)
async def create_sql_preset(preset: SqlPresetCreate, db: AsyncSession = Depends(get_db)):
    db_preset = SqlPreset(**preset.model_dump())
    db.add(db_preset)
    await db.commit()
    await db.refresh(db_preset)
    
    # Get type info
    db_type = None
    if db_preset.db_type_id:
        result = await db.execute(select(DatabaseType).where(DatabaseType.id == db_preset.db_type_id))
        db_type = result.scalar_one_or_none()
    
    return {
        **{c.name: getattr(db_preset, c.name) for c in db_preset.__table__.columns},
        "db_type_name": db_type.name if db_type else "Universal",
        "db_type_code": db_type.code if db_type else None,
    }

@api_router.put("/sql-presets/{preset_id}", response_model=SqlPresetResponse)
async def update_sql_preset(preset_id: int, preset: SqlPresetUpdate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(SqlPreset).where(SqlPreset.id == preset_id))
    db_preset = result.scalar_one_or_none()
    if not db_preset:
        raise HTTPException(status_code=404, detail="Preset not found")
    
    if preset.db_type_id is not None:
        db_preset.db_type_id = preset.db_type_id
    if preset.name is not None:
        db_preset.name = preset.name
    if preset.query is not None:
        db_preset.query = preset.query
    if preset.description is not None:
        db_preset.description = preset.description
    
    db_preset.updated_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(db_preset)
    
    # Get type info
    db_type = None
    if db_preset.db_type_id:
        result = await db.execute(select(DatabaseType).where(DatabaseType.id == db_preset.db_type_id))
        db_type = result.scalar_one_or_none()
    
    return {
        **{c.name: getattr(db_preset, c.name) for c in db_preset.__table__.columns},
        "db_type_name": db_type.name if db_type else "Universal",
        "db_type_code": db_type.code if db_type else None,
    }

@api_router.delete("/sql-presets/{preset_id}")
async def delete_sql_preset(preset_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(SqlPreset).where(SqlPreset.id == preset_id))
    await db.commit()
    return {"message": "SQL preset deleted"}


# SQL Execution
@api_router.post("/sql/execute", response_model=SqlExecuteResponse)
async def execute_sql(request: SqlExecuteRequest, db: AsyncSession = Depends(get_db)):
    """Executa uma query SQL usando a instância de plugin configurada na conexão"""
    from plugins.factory import get_plugin_for_instance
    from plugins.exceptions import PluginException
    
    # Buscar a conexão
    result = await db.execute(select(DatabaseConnection).where(DatabaseConnection.id == request.connection_id))
    conn = result.scalar_one_or_none()
    if not conn:
        raise HTTPException(status_code=404, detail="Connection not found")
    
    # Verificar se a conexão tem uma instância de plugin configurada
    if not conn.plugin_instance_id:
        raise HTTPException(
            status_code=422, 
            detail={
                "error": "plugin_not_configured",
                "message": "Esta conexão SQL não possui uma instância de plugin configurada. Configure uma instância na página de Conexões SQL."
            }
        )
    
    start_time = time.time()
    
    try:
        # Obter a instância de plugin configurada na conexão
        plugin = await get_plugin_for_instance(db, conn.plugin_instance_id)
        
        if not plugin:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "plugin_instance_not_found",
                    "message": f"Instância de plugin ID {conn.plugin_instance_id} não encontrada."
                }
            )
        
        # Resolver o tipo de banco configurado na conexão (ex.: MySQL) para
        # passar ao plugin — o formato ADO da connection string não carrega o tipo.
        conn_db_type = None
        if conn.db_type_id:
            dt_res = await db.execute(select(DatabaseType).where(DatabaseType.id == conn.db_type_id))
            dt = dt_res.scalar_one_or_none()
            if dt and dt.code:
                conn_db_type = dt.code

        # Executar a query SQL usando o plugin
        sql_result = await plugin.sql_request(
            conn.connection_string, request.query, ignore_cache=True, db_type=conn_db_type
        )
        
        execution_time = int((time.time() - start_time) * 1000)
        
        # Verificar se o resultado é um erro
        if sql_result.error:
            raise Exception(sql_result.error)
        
        # Extrair colunas e linhas do resultado
        columns = sql_result.columns
        # Converter rows de List[Dict] para List[List]
        rows = [[row.get(col, "") for col in columns] for row in sql_result.rows]
        
        # Marcar conexão como verificada
        conn.verified = True
        conn.last_verified_at = datetime.now(timezone.utc)
        
        # Salvar no histórico
        history = SqlQueryHistory(
            connection_id=conn.id,
            connection_name=conn.name,
            query=request.query,
            result=json.dumps({"columns": columns, "rows": rows}),
            success=True,
            execution_time_ms=execution_time
        )
        db.add(history)
        await db.commit()
        
        return {
            "success": True,
            "columns": columns,
            "rows": rows,
            "row_count": len(rows),
            "execution_time_ms": execution_time
        }
    
    except PluginException as e:
        execution_time = int((time.time() - start_time) * 1000)
        
        # Salvar erro no histórico
        history = SqlQueryHistory(
            connection_id=conn.id,
            connection_name=conn.name,
            query=request.query,
            success=False,
            error_message=str(e),
            execution_time_ms=execution_time
        )
        db.add(history)
        await db.commit()
        
        return {
            "success": False,
            "error_message": str(e),
            "execution_time_ms": execution_time
        }
    
    except Exception as e:
        execution_time = int((time.time() - start_time) * 1000)
        
        # Salvar erro no histórico
        history = SqlQueryHistory(
            connection_id=conn.id,
            connection_name=conn.name,
            query=request.query,
            success=False,
            error_message=str(e),
            execution_time_ms=execution_time
        )
        db.add(history)
        await db.commit()
        
        return {
            "success": False,
            "error_message": str(e),
            "execution_time_ms": execution_time
        }


# SQL Query History
@api_router.get("/sql/history", response_model=List[SqlQueryHistoryResponse])
async def get_sql_history(
    connection_id: Optional[int] = None,
    limit: int = 50,
    db: AsyncSession = Depends(get_db)
):
    """Retorna histórico de queries SQL executadas"""
    query = select(SqlQueryHistory).order_by(desc(SqlQueryHistory.executed_at)).limit(limit)
    
    if connection_id:
        query = query.where(SqlQueryHistory.connection_id == connection_id)
    
    result = await db.execute(query)
    return result.scalars().all()

@api_router.get("/sql/history/{history_id}", response_model=SqlQueryHistoryResponse)
async def get_sql_history_item(history_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(SqlQueryHistory).where(SqlQueryHistory.id == history_id))
    history = result.scalar_one_or_none()
    if not history:
        raise HTTPException(status_code=404, detail="History item not found")
    return history

@api_router.delete("/sql/history/{history_id}")
async def delete_sql_history_item(history_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(SqlQueryHistory).where(SqlQueryHistory.id == history_id))
    await db.commit()
    return {"message": "History item deleted"}

@api_router.delete("/sql/history")
async def clear_sql_history(connection_id: Optional[int] = None, db: AsyncSession = Depends(get_db)):
    """Limpa o histórico de queries (opcionalmente filtrado por conexão)"""
    if connection_id:
        await db.execute(delete(SqlQueryHistory).where(SqlQueryHistory.connection_id == connection_id))
    else:
        await db.execute(delete(SqlQueryHistory))
    await db.commit()
    return {"message": "History cleared"}


# Plugins API
@api_router.get("/plugins")
async def get_available_plugins():
    """Get list of available plugins with their configuration schema"""
    from plugins.factory import PluginFactory, PLUGIN_REGISTRY
    
    plugins = {}
    for plugin_type, plugin_class in PLUGIN_REGISTRY.items():
        plugins[plugin_type] = {
            **plugin_class.get_plugin_info(),
            "config_schema": plugin_class.get_config_schema()
        }
    
    return plugins


@api_router.get("/plugins/{plugin_type}")
async def get_plugin_info(plugin_type: str):
    """Get detailed info about a specific plugin"""
    from plugins.factory import PLUGIN_REGISTRY
    
    if plugin_type not in PLUGIN_REGISTRY:
        raise HTTPException(status_code=404, detail=f"Plugin '{plugin_type}' not found")
    
    plugin_class = PLUGIN_REGISTRY[plugin_type]
    return {
        **plugin_class.get_plugin_info(),
        "config_schema": plugin_class.get_config_schema()
    }


@api_router.post("/plugins/{plugin_type}/health")
async def check_plugin_health(
    plugin_type: str,
    config: dict,
    proxy_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db)
):
    """Check plugin health with provided configuration and optional proxy_id"""
    from plugins.factory import (
        PluginFactory, get_proxy_config_by_id, apply_direct_interaction_proxy_config
    )
    from credential_verification import mark_credential_verified

    try:
        proxy_config = await get_proxy_config_by_id(db, proxy_id) if proxy_id else None
        proxy_url = proxy_config.get("proxy_url") if proxy_config else None

        # Apply the proxy's credentials and DNS servers, same as a real operation
        if plugin_type == "direct_interaction":
            try:
                config = apply_direct_interaction_proxy_config(
                    config, proxy_config, "Interação Direta"
                )
            except ValueError as e:
                return {
                    "healthy": False,
                    "message": str(e),
                    "details": {
                        "proxy_type": proxy_config.get("proxy_type"),
                        "required": ["socks4", "socks5"]
                    }
                }

        plugin = PluginFactory.create_plugin(plugin_type, config, proxy_url)
        health = await plugin.health_check()

        # If health check passed and proxy was used, verify the proxy credential
        if health.get("healthy") and proxy_config and proxy_config.get("credential_id"):
            try:
                await mark_credential_verified(db, proxy_config["credential_id"], context="Proxy/Health Check")
            except Exception as e:
                logger.warning(f"Error verifying proxy credential: {e}")

        return health
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        return {
            "healthy": False,
            "message": str(e),
            "details": {}
        }


@api_router.post("/plugins/{plugin_type}/validate")
async def validate_plugin_config(plugin_type: str, config: dict):
    """Validate plugin configuration"""
    from plugins.factory import PluginFactory
    
    try:
        plugin = PluginFactory.create_plugin(plugin_type, config, None)
        return plugin.validate_config()
    except ValueError as e:
        return {
            "valid": False,
            "missing_keys": [],
            "errors": [str(e)]
        }


# ==================== Plugin Instances CRUD ====================

@api_router.get("/plugin-instances", response_model=List[PluginInstanceResponse])
async def get_plugin_instances(
    plugin_type: Optional[str] = None,
    active_only: bool = False,
    db: AsyncSession = Depends(get_db)
):
    """List all plugin instances, optionally filtered by type"""
    query = select(PluginInstance)
    if plugin_type:
        query = query.where(PluginInstance.plugin_type == plugin_type)
    if active_only:
        query = query.where(PluginInstance.is_active == True)
    query = query.order_by(PluginInstance.plugin_type, PluginInstance.name)
    result = await db.execute(query)
    return result.scalars().all()


@api_router.get("/plugin-instances/{instance_id}", response_model=PluginInstanceResponse)
async def get_plugin_instance(instance_id: int, db: AsyncSession = Depends(get_db)):
    """Get a specific plugin instance by ID"""
    result = await db.execute(select(PluginInstance).where(PluginInstance.id == instance_id))
    instance = result.scalar_one_or_none()
    if not instance:
        raise HTTPException(status_code=404, detail="Instância de plugin não encontrada")
    return instance


@api_router.post("/plugin-instances", response_model=PluginInstanceResponse)
async def create_plugin_instance(instance: PluginInstanceCreate, db: AsyncSession = Depends(get_db)):
    """Create a new plugin instance"""
    # Validate plugin type
    valid_types = ["soap_api", "direct_interaction", "s3"]
    if instance.plugin_type not in valid_types:
        raise HTTPException(
            status_code=400, 
            detail=f"Tipo de plugin inválido. Use: {', '.join(valid_types)}"
        )
    
    # If setting as default, unset other defaults of same type
    if instance.is_default:
        await db.execute(
            update(PluginInstance)
            .where(PluginInstance.plugin_type == instance.plugin_type)
            .values(is_default=False)
        )
    
    db_instance = PluginInstance(**instance.model_dump())
    db.add(db_instance)
    await db.commit()
    await db.refresh(db_instance)
    return db_instance


@api_router.put("/plugin-instances/{instance_id}", response_model=PluginInstanceResponse)
async def update_plugin_instance(
    instance_id: int, 
    instance: PluginInstanceUpdate, 
    db: AsyncSession = Depends(get_db)
):
    """Update a plugin instance"""
    result = await db.execute(select(PluginInstance).where(PluginInstance.id == instance_id))
    db_instance = result.scalar_one_or_none()
    
    if not db_instance:
        raise HTTPException(status_code=404, detail="Instância de plugin não encontrada")
    
    update_data = instance.model_dump(exclude_unset=True)
    
    # If setting as default, unset other defaults of same type
    if update_data.get("is_default"):
        await db.execute(
            update(PluginInstance)
            .where(PluginInstance.plugin_type == db_instance.plugin_type)
            .where(PluginInstance.id != instance_id)
            .values(is_default=False)
        )
    
    for key, value in update_data.items():
        setattr(db_instance, key, value)
    
    await db.commit()
    await db.refresh(db_instance)
    return db_instance


@api_router.delete("/plugin-instances/{instance_id}")
async def delete_plugin_instance(instance_id: int, db: AsyncSession = Depends(get_db)):
    """Delete a plugin instance"""
    # Check if any servers are using this instance
    result = await db.execute(
        select(Server).where(Server.plugin_instance_id == instance_id).limit(1)
    )
    server_using = result.scalar_one_or_none()
    
    if server_using:
        raise HTTPException(
            status_code=400, 
            detail=f"Não é possível excluir: servidor '{server_using.name}' está usando esta instância"
        )
    
    await db.execute(delete(PluginInstance).where(PluginInstance.id == instance_id))
    await db.commit()
    return {"message": "Instância de plugin excluída"}


@api_router.post("/plugin-instances/{instance_id}/health")
async def check_plugin_instance_health(instance_id: int, db: AsyncSession = Depends(get_db)):
    """Check health of a plugin instance using its own proxy_id"""
    from plugins.factory import (
        PluginFactory, get_proxy_config_for_instance, apply_direct_interaction_proxy_config
    )
    from credential_verification import mark_credential_verified

    result = await db.execute(select(PluginInstance).where(PluginInstance.id == instance_id))
    instance = result.scalar_one_or_none()

    if not instance:
        raise HTTPException(status_code=404, detail="Instância de plugin não encontrada")

    try:
        proxy_config = await get_proxy_config_for_instance(db, instance)
        proxy_url = proxy_config.get("proxy_url") if proxy_config else None
        config = instance.config or {}

        # For SOAP API, validate URL is in config
        if instance.plugin_type == "soap_api":
            if "soap_url" not in config:
                soap_result = await db.execute(select(SoapApiUrl).limit(1))
                soap_api = soap_result.scalar_one_or_none()
                if soap_api:
                    config["soap_url"] = soap_api.uri
                else:
                    return {
                        "healthy": False,
                        "message": "URL do SOAP não configurada na instância",
                        "details": {"missing": "soap_url"}
                    }

        # Apply the proxy's credentials and DNS servers, same as a real operation
        if instance.plugin_type == "direct_interaction":
            try:
                config = apply_direct_interaction_proxy_config(
                    config, proxy_config, instance.name
                )
            except ValueError as e:
                return {
                    "healthy": False,
                    "message": str(e),
                    "details": {
                        "proxy_type": proxy_config.get("proxy_type"),
                        "required": ["socks4", "socks5"]
                    }
                }

        plugin = PluginFactory.create_plugin(instance.plugin_type, config, proxy_url)

        # For S3 plugin, load and set the aws credential so the health check can connect
        if instance.plugin_type == "s3":
            cred_id = (config or {}).get("credential_id")
            if cred_id:
                cred_result = await db.execute(select(Credential).where(Credential.id == cred_id))
                credential = cred_result.scalar_one_or_none()
                if credential and credential.credential_type == "aws":
                    plugin.set_credential({
                        "id": credential.id,
                        "credential_type": "aws",
                        "aws_access_key_id": credential.aws_access_key_id,
                        "aws_secret_access_key": credential.aws_secret_access_key,
                    }, credential_id=credential.id)

        health = await plugin.health_check()

        # If health check passed and proxy was used, verify the proxy credential
        if health.get("healthy") and proxy_config and proxy_config.get("credential_id"):
            try:
                await mark_credential_verified(db, proxy_config["credential_id"], context="Proxy/Health Check")
            except Exception as e:
                logger.warning(f"Error verifying proxy credential: {e}")

        return health
    except Exception as e:
        return {
            "healthy": False,
            "message": str(e),
            "details": {}
        }


# ==================== End Plugin Instances CRUD ====================


# Proxy Servers CRUD

def _normalize_dns_servers(dns_servers: Optional[str]) -> Optional[str]:
    """
    Validate and normalize a comma-separated list of DNS server IPs.

    Hostnames are rejected: these servers are queried through the tunnel, so
    resolving their own names would need the DNS we are trying to reach.

    Returns the normalized string, or None when the list is empty.
    """
    if not dns_servers or not dns_servers.strip():
        return None

    normalized = []
    for entry in dns_servers.split(','):
        entry = entry.strip()
        if not entry:
            continue
        try:
            ipaddress.ip_address(entry)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=f"Servidor DNS inválido: '{entry}'. Informe endereços IP separados por vírgula."
            )
        if entry not in normalized:
            normalized.append(entry)

    return ','.join(normalized) if normalized else None


@api_router.post("/proxy-servers", response_model=ProxyServerResponse)
async def create_proxy_server(proxy: ProxyServerCreate, db: AsyncSession = Depends(get_db)):
    data = proxy.model_dump()
    data["dns_servers"] = _normalize_dns_servers(data.get("dns_servers"))
    db_proxy = ProxyServer(**data)
    db.add(db_proxy)
    await db.commit()
    await db.refresh(db_proxy)
    return db_proxy

@api_router.get("/proxy-servers", response_model=List[ProxyServerResponse])
async def get_proxy_servers(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ProxyServer))
    return result.scalars().all()

@api_router.delete("/proxy-servers/{proxy_id}")
async def delete_proxy_server(proxy_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(ProxyServer).where(ProxyServer.id == proxy_id))
    await db.commit()
    return {"message": "Proxy server deleted"}

@api_router.put("/proxy-servers/{proxy_id}", response_model=ProxyServerResponse)
async def update_proxy_server(proxy_id: int, proxy: ProxyServerUpdate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ProxyServer).where(ProxyServer.id == proxy_id))
    db_proxy = result.scalar_one_or_none()
    
    if not db_proxy:
        raise HTTPException(status_code=404, detail="Proxy server não encontrado")
    
    update_data = proxy.model_dump(exclude_unset=True)
    if "dns_servers" in update_data:
        update_data["dns_servers"] = _normalize_dns_servers(update_data["dns_servers"])
    for key, value in update_data.items():
        setattr(db_proxy, key, value)

    await db.commit()
    await db.refresh(db_proxy)
    return db_proxy

# Scan Pools CRUD

def _validate_ip_list(ip_string: str, field_name: str):
    """Validate comma-separated list of IPs or CIDR subnets"""
    if not ip_string:
        return
    for entry in ip_string.split(','):
        entry = entry.strip()
        if not entry:
            continue
        # CIDR notation: 192.168.1.0/24
        if '/' in entry:
            parts = entry.split('/')
            if len(parts) != 2:
                raise HTTPException(status_code=422, detail=f"{field_name}: '{entry}' não é um IP/CIDR válido")
            ip_part, mask = parts
            if not is_valid_ipv4(ip_part):
                raise HTTPException(status_code=422, detail=f"{field_name}: '{entry}' não é um IP/CIDR válido")
            try:
                mask_num = int(mask)
                if mask_num < 0 or mask_num > 32:
                    raise ValueError
            except ValueError:
                raise HTTPException(status_code=422, detail=f"{field_name}: máscara CIDR inválida em '{entry}' (0-32)")
        else:
            if not is_valid_ipv4(entry):
                raise HTTPException(status_code=422, detail=f"{field_name}: '{entry}' não é um IPv4 válido")

@api_router.post("/scan-pools", response_model=ScanPoolResponse)
async def create_scan_pool(pool: ScanPoolCreate, db: AsyncSession = Depends(get_db)):
    _validate_ip_list(pool.include_ips, "include_ips")
    _validate_ip_list(pool.exclude_ips, "exclude_ips")
    db_pool = ScanPool(**pool.model_dump())
    db.add(db_pool)
    await db.commit()
    await db.refresh(db_pool)
    return db_pool

@api_router.get("/scan-pools", response_model=List[ScanPoolResponse])
async def get_scan_pools(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ScanPool))
    return result.scalars().all()

@api_router.get("/scan-pools/{pool_id}", response_model=ScanPoolResponse)
async def get_scan_pool(pool_id: int, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(ScanPool).where(ScanPool.id == pool_id))
    db_pool = result.scalar_one_or_none()
    if not db_pool:
        raise HTTPException(status_code=404, detail="Scan pool não encontrado")
    return db_pool

@api_router.put("/scan-pools/{pool_id}", response_model=ScanPoolResponse)
async def update_scan_pool(pool_id: int, pool: ScanPoolUpdate, db: AsyncSession = Depends(get_db)):
    if pool.include_ips is not None:
        _validate_ip_list(pool.include_ips, "include_ips")
    if pool.exclude_ips is not None:
        _validate_ip_list(pool.exclude_ips, "exclude_ips")

    result = await db.execute(select(ScanPool).where(ScanPool.id == pool_id))
    db_pool = result.scalar_one_or_none()

    if not db_pool:
        raise HTTPException(status_code=404, detail="Scan pool não encontrado")

    update_data = pool.model_dump(exclude_unset=True)
    for key, value in update_data.items():
        setattr(db_pool, key, value)

    await db.commit()
    await db.refresh(db_pool)
    return db_pool

@api_router.delete("/scan-pools/{pool_id}")
async def delete_scan_pool(pool_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(ScanPool).where(ScanPool.id == pool_id))
    await db.commit()
    return {"message": "Scan pool deleted"}

# SOAP API URLs CRUD
@api_router.post("/soap-apis", response_model=SoapApiUrlResponse)
async def create_soap_api(soap_api: SoapApiUrlCreate, db: AsyncSession = Depends(get_db)):
    db_soap_api = SoapApiUrl(**soap_api.model_dump())
    db.add(db_soap_api)
    await db.commit()
    await db.refresh(db_soap_api)
    return db_soap_api

@api_router.get("/soap-apis", response_model=List[SoapApiUrlResponse])
async def get_soap_apis(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(SoapApiUrl))
    return result.scalars().all()

@api_router.delete("/soap-apis/{soap_api_id}")
async def delete_soap_api(soap_api_id: int, db: AsyncSession = Depends(get_db)):
    await db.execute(delete(SoapApiUrl).where(SoapApiUrl.id == soap_api_id))
    await db.commit()
    return {"message": "SOAP API deleted"}

# App Config
@api_router.get("/config", response_model=List[AppConfigResponse])
async def get_config(db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(AppConfig))
    return result.scalars().all()

@api_router.put("/config", response_model=AppConfigResponse)
async def update_config(config: AppConfigUpdate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(AppConfig).where(AppConfig.key == config.key))
    db_config = result.scalar_one_or_none()
    
    if db_config:
        db_config.value = config.value
        db_config.updated_at = datetime.now(timezone.utc)
    else:
        db_config = AppConfig(**config.model_dump())
        db.add(db_config)
    
    await db.commit()
    await db.refresh(db_config)
    return db_config

# Active Proxy Management

# SOAP Operations
@api_router.post("/soap/resolve", response_model=SoapOperationResponse)
async def soap_resolve(
    request: SoapOperationRequest,
    db: AsyncSession = Depends(get_db)
):
    soap_service = await get_default_soap_service(db)
    params = {"s1": request.s1, "s2": request.s2}
    
    try:
        result = await soap_service.call_soap_operation(
            db, "Resolve", params, request.ignore_cache
        )
        
        # Retorna o resultado completo (lista de IPs) para Operações SOAP
        return {
            "operation": "Resolve",
            "result": result,  # Resultado completo com todos os IPs
            "from_cache": not request.ignore_cache
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@api_router.post("/soap/resolve-ipv4")
async def soap_resolve_ipv4(
    request: SoapOperationRequest,
    db: AsyncSession = Depends(get_db)
):
    """Resolve priorizando IPv4 - usado para adicionar servidores"""
    import traceback
    
    # Se plugin_instance_id foi fornecido, usar a instância específica
    if request.plugin_instance_id:
        try:
            from plugins.factory import get_plugin_for_instance
            
            plugin = await get_plugin_for_instance(db, request.plugin_instance_id)
            
            if not plugin:
                raise HTTPException(
                    status_code=404, 
                    detail="Instância de plugin não encontrada"
                )
            
            # Verificar se o plugin tem o método resolve_address
            if not hasattr(plugin, 'resolve_address'):
                raise HTTPException(
                    status_code=400,
                    detail="O plugin selecionado não suporta resolução de nomes"
                )
            
            # Chamar resolve_address do plugin
            result = await plugin.resolve_address(request.s1, ignore_cache=request.ignore_cache)
            
            # Extrair IPv4 prioritário do resultado
            ipv4_result = extract_ipv4_from_resolve_result(result)
            
            return {
                "operation": "Resolve",
                "result": ipv4_result or result,
                "from_cache": not request.ignore_cache,
                "plugin_instance_id": request.plugin_instance_id
            }
        except HTTPException:
            raise
        except Exception as e:
            error_traceback = traceback.format_exc()
            logger.error(f"Error resolving IP with plugin instance {request.plugin_instance_id}: {e}\n{error_traceback}")
            raise HTTPException(
                status_code=500, 
                detail={
                    "error": "plugin_error",
                    "message": f"Erro ao resolver IP: {str(e)}",
                    "plugin_instance_id": request.plugin_instance_id
                }
            )
    
    # Fallback para o serviço SOAP padrão (compatibilidade)
    soap_service = await get_default_soap_service(db)
    params = {"s1": request.s1, "s2": request.s2}
    
    try:
        result = await soap_service.call_soap_operation(
            db, "Resolve", params, request.ignore_cache
        )
        
        # Extrair IPv4 prioritário do resultado
        ipv4_result = extract_ipv4_from_resolve_result(result)
        
        return {
            "operation": "Resolve",
            "result": ipv4_result or result,  # Retorna IPv4 se encontrado
            "from_cache": not request.ignore_cache
        }
    except Exception as e:
        error_traceback = traceback.format_exc()
        logger.error(f"Error resolving IP with default SOAP service: {e}\n{error_traceback}")
        raise HTTPException(
            status_code=500, 
            detail={
                "error": "soap_error",
                "message": f"Erro ao resolver IP: {str(e)}"
            }
        )

@api_router.post("/soap/shares", response_model=SoapOperationResponse)
async def soap_shares(
    request: SoapOperationRequest,
    db: AsyncSession = Depends(get_db)
):
    soap_service = await get_default_soap_service(db)
    params = {"s1": request.s1, "s2": request.s2}
    
    try:
        result = await soap_service.call_soap_operation(
            db, "Shares", params, request.ignore_cache
        )
        return {
            "operation": "Shares",
            "result": result,
            "from_cache": not request.ignore_cache
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@api_router.post("/soap/exec", response_model=SoapOperationResponse)
async def soap_exec(
    request: SoapOperationRequest,
    db: AsyncSession = Depends(get_db)
):
    if not request.connStr or not request.query:
        raise HTTPException(status_code=400, detail="connStr and query are required")
    
    soap_service = await get_default_soap_service(db)
    params = {"connStr": request.connStr, "query": request.query}
    
    try:
        result = await soap_service.call_soap_operation(
            db, "Exec", params, request.ignore_cache
        )
        return {
            "operation": "Exec",
            "result": result,
            "from_cache": not request.ignore_cache
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@api_router.post("/soap/exec4", response_model=SoapOperationResponse)
async def soap_exec4(
    request: SoapOperationRequest,
    db: AsyncSession = Depends(get_db)
):
    soap_service = await get_default_soap_service(db)
    params = {"s1": request.s1, "s2": request.s2}
    
    try:
        result = await soap_service.call_soap_operation(
            db, "Exec4", params, request.ignore_cache
        )
        return {
            "operation": "Exec4",
            "result": result,
            "from_cache": not request.ignore_cache
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@api_router.post("/soap/exec5", response_model=SoapOperationResponse)
async def soap_exec5(
    request: SoapOperationRequest,
    db: AsyncSession = Depends(get_db)
):
    soap_service = await get_default_soap_service(db)
    params = {"s1": request.s1, "s2": request.s2, "l1": 0, "l2": 0}
    
    try:
        result = await soap_service.call_soap_operation(
            db, "Exec5", params, request.ignore_cache
        )
        return {
            "operation": "Exec5",
            "result": result,
            "from_cache": not request.ignore_cache
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# Cache management
@api_router.get("/cache/stats")
async def get_cache_stats(db: AsyncSession = Depends(get_db)):
    """Retorna estatísticas do cache em arquivos"""
    cache_dir = Path(__file__).parent / "storage" / ".cache"
    
    stats = {
        "total_entries": 0,
        "total_size_bytes": 0,
        "operations": {}
    }
    
    if cache_dir.exists():
        for cache_file in cache_dir.glob("*.json"):
            try:
                stats["total_entries"] += 1
                stats["total_size_bytes"] += cache_file.stat().st_size
                
                with open(cache_file, 'r', encoding='utf-8') as f:
                    cache_data = json.load(f)
                    operation = cache_data.get('operation', 'unknown')
                    if operation not in stats["operations"]:
                        stats["operations"][operation] = 0
                    stats["operations"][operation] += 1
            except Exception:
                pass
    
    stats["total_size_formatted"] = format_size(stats["total_size_bytes"])
    return stats

@api_router.delete("/cache/clear")
async def clear_cache(db: AsyncSession = Depends(get_db)):
    """Limpa o cache de arquivos"""
    import shutil
    cache_dir = Path(__file__).parent / "storage" / ".cache"
    
    if cache_dir.exists():
        # Remover todos os arquivos de cache
        for cache_file in cache_dir.glob("*.json"):
            try:
                cache_file.unlink()
            except Exception as e:
                logging.warning(f"Erro ao remover arquivo de cache {cache_file}: {e}")
    
    return {"message": "Cache cleared"}


# Offline Mode endpoints
@api_router.get("/offline-mode")
async def get_offline_mode(db: AsyncSession = Depends(get_db)):
    """Retorna o status atual do modo offline"""
    result = await db.execute(select(AppConfig).where(AppConfig.key == "offline_mode"))
    config = result.scalar_one_or_none()
    is_offline = config and config.value.lower() == "true"
    return {"offline_mode": is_offline}

@api_router.put("/offline-mode")
async def set_offline_mode(enabled: bool, db: AsyncSession = Depends(get_db)):
    """Define o status do modo offline"""
    result = await db.execute(select(AppConfig).where(AppConfig.key == "offline_mode"))
    config = result.scalar_one_or_none()
    
    if config:
        config.value = "true" if enabled else "false"
        config.updated_at = datetime.now(timezone.utc)
    else:
        config = AppConfig(key="offline_mode", value="true" if enabled else "false")
        db.add(config)
    
    await db.commit()
    return {"offline_mode": enabled, "message": f"Modo offline {'ativado' if enabled else 'desativado'}"}


# Servers CRUD
@api_router.post("/servers", response_model=ServerResponse)
async def create_server(server: ServerCreate, db: AsyncSession = Depends(get_db)):
    db_server = Server(
        guid=str(uuid.uuid4()),
        name=server.name,
        ip=server.ip,
        plugin_instance_id=server.plugin_instance_id,
        plugin_type=server.plugin_type or "soap_api",
        plugin_config=server.plugin_config
    )
    db.add(db_server)
    await db.commit()
    await db.refresh(db_server)
    return db_server

@api_router.get("/servers", response_model=List[ServerResponse])
async def get_servers(db: AsyncSession = Depends(get_db_readonly)):
    from database import PluginInstance, GitleaksFinding, ServerShare, ServerItem
    from sqlalchemy import func, desc, nulls_last
    
    # Ordenar por última interação (mais recentes primeiro), depois por nome
    result = await db.execute(
        select(Server).order_by(
            nulls_last(desc(Server.last_verified_at)),
            Server.name
        )
    )
    servers = result.scalars().all()
    
    # Buscar nomes das instâncias de plugin
    plugin_ids = [s.plugin_instance_id for s in servers if s.plugin_instance_id]
    plugin_names = {}
    
    if plugin_ids:
        plugin_result = await db.execute(
            select(PluginInstance).where(PluginInstance.id.in_(plugin_ids))
        )
        for pi in plugin_result.scalars().all():
            plugin_names[pi.id] = pi.name
    
    # Buscar contagem de leaks por servidor (excluindo falsos positivos)
    leaks_result = await db.execute(
        select(
            GitleaksFinding.server_id,
            func.count(GitleaksFinding.id).label('leaks_count')
        )
        .where(
            GitleaksFinding.server_id.isnot(None),
            GitleaksFinding.is_false_positive == False
        )
        .group_by(GitleaksFinding.server_id)
    )
    leaks_by_server = {row.server_id: row.leaks_count for row in leaks_result}
    
    # Buscar contagem de shares com acesso negado por servidor
    server_guids = [s.guid for s in servers]
    access_denied_result = await db.execute(
        select(
            ServerShare.server_guid,
            func.count(ServerShare.id).label('denied_count')
        )
        .where(
            ServerShare.server_guid.in_(server_guids),
            ServerShare.access_denied == True
        )
        .group_by(ServerShare.server_guid)
    )
    access_denied_by_server = {row.server_guid: row.denied_count for row in access_denied_result}
    
    # Buscar contagem de itens descobertos (ServerItems) por servidor
    discovered_items_result = await db.execute(
        select(
            ServerItem.server_guid,
            func.count(ServerItem.id).label('items_count')
        )
        .where(ServerItem.server_guid.in_(server_guids))
        .group_by(ServerItem.server_guid)
    )
    discovered_items_by_server = {row.server_guid: row.items_count for row in discovered_items_result}
    
    # Construir resposta com nomes das instâncias e contagem de leaks
    response = []
    for server in servers:
        leaks_count = leaks_by_server.get(server.id, 0)
        access_denied_shares = access_denied_by_server.get(server.guid, 0)
        discovered_items = discovered_items_by_server.get(server.guid, 0)
        
        # Calcular índice de risco (0-100)
        # Fórmula: considera leaks (peso maior), shares e arquivos baixados
        risk_score = 0.0
        if leaks_count > 0:
            # Leaks têm peso principal: cada leak adiciona pontos
            # 1-5 leaks: 20-40 pontos, 6-20 leaks: 40-70 pontos, 20+: 70-100 pontos
            if leaks_count <= 5:
                risk_score = 20 + (leaks_count * 4)  # 24-40
            elif leaks_count <= 20:
                risk_score = 40 + ((leaks_count - 5) * 2)  # 42-70
            else:
                risk_score = min(70 + ((leaks_count - 20) * 0.5), 100)  # 70-100
        
        # Adicionar pontos baseados em shares e downloads (menor peso)
        if server.shares_count > 0:
            risk_score = min(risk_score + min(server.shares_count * 0.5, 10), 100)
        if server.downloaded_files_count > 0:
            risk_score = min(risk_score + min(server.downloaded_files_count * 0.1, 10), 100)
        
        response.append(ServerResponse(
            id=server.id,
            guid=server.guid,
            name=server.name,
            ip=server.ip,
            verified=server.verified,
            favorite=server.favorite,
            is_checked=server.is_checked,
            shares_count=server.shares_count,
            downloaded_files_count=server.downloaded_files_count,
            leaks_count=leaks_count,
            risk_score=round(risk_score, 1),
            access_denied_shares_count=access_denied_shares,
            discovered_items_count=discovered_items,
            last_verified_at=server.last_verified_at,
            created_at=server.created_at,
            plugin_instance_id=server.plugin_instance_id,
            plugin_instance_name=plugin_names.get(server.plugin_instance_id) if server.plugin_instance_id else None,
            plugin_type=server.plugin_type,
            plugin_config=server.plugin_config,
            has_no_admin_shares=server.has_no_admin_shares,
            is_unreachable=server.is_unreachable,
            deletion_state=getattr(server, "deletion_state", None),
        ))

    return response

@api_router.get("/servers/{server_id}", response_model=ServerResponse)
async def get_server(
    server_id: int, 
    refresh: bool = False,
    db: AsyncSession = Depends(get_db)
):
    """
    Obtém informações do servidor.
    Se refresh=True ou se nunca foi verificado, atualiza IP via SOAP Resolve.
    Se o IP já for válido, não faz o resolve.
    """
    from sqlalchemy import func
    
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Função para verificar se é um IP válido
    def is_valid_ip(ip: str) -> bool:
        if not ip:
            return False
        import re
        ip_pattern = r'^(\d{1,3}\.){3}\d{1,3}$'
        if not re.match(ip_pattern, ip):
            return False
        parts = ip.split('.')
        return all(0 <= int(part) <= 255 for part in parts)
    
    # Verificar se precisa atualizar (refresh=True ou nunca verificado)
    should_refresh = refresh or not server.verified
    
    # Se o IP já for válido, não precisa resolver
    if is_valid_ip(server.ip):
        should_refresh = False
        # Marcar como verificado se ainda não estiver
        if not server.verified:
            server.verified = True
            server.last_verified_at = datetime.now(timezone.utc)
            await db.commit()
            await db.refresh(server)
    
    if should_refresh:
        try:
            soap_service = await get_default_soap_service(db)
            # Resolve para obter IP atualizado
            params = {"s1": server.name, "s2": ""}
            result_str = await soap_service.call_soap_operation(db, "Resolve", params, refresh)
            
            # Extrair IPv4 prioritário do resultado
            ipv4_address = extract_ipv4_from_resolve_result(result_str)
            
            # Se retornou IP válido, atualiza
            if ipv4_address:
                server.ip = ipv4_address
                server.verified = True
                server.last_verified_at = datetime.now(timezone.utc)
                await db.commit()
                await db.refresh(server)
        except Exception as e:
            # Log o erro mas continua retornando os dados do DB
            import logging
            logging.getLogger(__name__).warning(f"Failed to refresh server via SOAP: {e}")
    
    # Buscar nome da instância do plugin se configurada
    plugin_instance_name = None
    if server.plugin_instance_id:
        plugin_result = await db.execute(
            select(PluginInstance).where(PluginInstance.id == server.plugin_instance_id)
        )
        plugin_instance = plugin_result.scalar_one_or_none()
        if plugin_instance:
            plugin_instance_name = plugin_instance.name
    
    # Buscar contagem de shares com acesso negado
    from database import ServerShare, ServerItem
    access_denied_result = await db.execute(
        select(func.count(ServerShare.id))
        .where(
            ServerShare.server_guid == server.guid,
            ServerShare.access_denied == True
        )
    )
    access_denied_shares = access_denied_result.scalar() or 0
    
    # Buscar contagem de itens descobertos (ServerItems)
    discovered_items_result = await db.execute(
        select(func.count(ServerItem.id))
        .where(ServerItem.server_guid == server.guid)
    )
    discovered_items = discovered_items_result.scalar() or 0
    
    # Retornar resposta com nome da instância
    return ServerResponse(
        id=server.id,
        guid=server.guid,
        name=server.name,
        ip=server.ip,
        verified=server.verified,
        favorite=server.favorite,
        is_checked=server.is_checked,
        shares_count=server.shares_count,
        downloaded_files_count=server.downloaded_files_count,
        access_denied_shares_count=access_denied_shares,
        discovered_items_count=discovered_items,
        last_verified_at=server.last_verified_at,
        created_at=server.created_at,
        plugin_instance_id=server.plugin_instance_id,
        plugin_instance_name=plugin_instance_name,
        plugin_type=server.plugin_type,
        plugin_config=server.plugin_config,
        has_no_admin_shares=server.has_no_admin_shares,
        is_unreachable=server.is_unreachable
    )

@api_router.put("/servers/{server_id}", response_model=ServerResponse)
async def update_server_full(server_id: int, server: ServerCreate, db: AsyncSession = Depends(get_db)):
    result = await db.execute(select(Server).where(Server.id == server_id))
    db_server = result.scalar_one_or_none()
    if not db_server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    db_server.name = server.name
    db_server.ip = server.ip
    await db.commit()
    await db.refresh(db_server)
    return db_server

class ServerDeleteRequest(BaseModel):
    confirm_name: str = ""   # deve bater com server.name (confirmação do operador)


@api_router.post("/servers/{server_id}/request-delete")
async def request_delete_server(server_id: int, req: ServerDeleteRequest,
                                db: AsyncSession = Depends(get_db)):
    """Marca o servidor para EXCLUSÃO ASSÍNCRONA (o deletion_worker executa:
    índice OpenSearch -> storage em disco (backup) -> hard-delete no banco). Exige
    confirmação digitando o nome exato do servidor. A exclusão roda em background
    pelo cron/worker porque pode demorar pelo volume de dados."""
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Servidor não encontrado")
    if (req.confirm_name or "").strip() != (server.name or "").strip():
        raise HTTPException(status_code=400,
                            detail="Confirmação inválida: digite o nome exato do servidor.")
    if server.deletion_state in ("pending", "running"):
        return {"success": True, "already": True, "deletion_state": server.deletion_state}
    server.deletion_state = "pending"
    server.deletion_requested_at = datetime.now(timezone.utc)
    server.deletion_error = None
    await db.commit()
    return {"success": True, "deletion_state": "pending"}


@api_router.delete("/servers/{server_id}")
async def delete_server(server_id: int, db: AsyncSession = Depends(get_db)):
    """
    [LEGADO/síncrono] Exclui um servidor imediatamente. A UI agora usa
    POST /servers/{id}/request-delete (exclusão async via deletion_worker).
    - Move o diretório de storage para storage_deleted
    - Exporta os dados do servidor em JSON junto com o diretório
    """
    import shutil
    import json
    from storage_utils import get_server_storage_path, STORAGE_BASE_PATH
    
    # Buscar servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Servidor não encontrado")
    
    # Coletar dados para export antes da exclusão
    export_data = {
        "server": {
            "id": server.id,
            "guid": server.guid,
            "name": server.name,
            "ip": server.ip,
            "verified": server.verified,
            "shares_count": server.shares_count,
            "downloaded_files_count": server.downloaded_files_count,
            "last_verified_at": server.last_verified_at.isoformat() if server.last_verified_at else None,
            "created_at": server.created_at.isoformat() if server.created_at else None,
            "plugin_instance_id": server.plugin_instance_id,
            "plugin_type": server.plugin_type,
            "plugin_config": server.plugin_config
        },
        "credential": None,
        "shares": [],
        "items": [],
        "downloaded_files": [],
        "gitleaks_findings": [],
        "deleted_at": datetime.now(timezone.utc).isoformat()
    }
    
    # Buscar credencial usada (via plugin_instance config)
    if server.plugin_instance_id:
        pi_result = await db.execute(
            select(PluginInstance).where(PluginInstance.id == server.plugin_instance_id)
        )
        plugin_instance = pi_result.scalar_one_or_none()
        if plugin_instance:
            # Extrair credential_id do config do plugin
            config = plugin_instance.config or {}
            credential_id = config.get('credential_id')
            
            if credential_id:
                cred_result = await db.execute(
                    select(Credential).where(Credential.id == credential_id)
                )
                credential = cred_result.scalar_one_or_none()
                if credential:
                    export_data["credential"] = {
                        "id": credential.id,
                        "name": credential.name,
                        "credential_type": credential.credential_type,
                        "username": credential.username,
                        # Não exportar dados sensíveis como password/ntlm_hash
                    }
    
    # Buscar shares
    shares_result = await db.execute(
        select(ServerShare).where(ServerShare.server_guid == server.guid)
    )
    shares = shares_result.scalars().all()
    for share in shares:
        export_data["shares"].append({
            "id": share.id,
            "share_name": share.share_name,
            "share_type": share.share_type,
            "remark": share.remark,
            "access_denied": share.access_denied,
            "has_children": share.has_children,
            "discovered_at": share.discovered_at.isoformat() if share.discovered_at else None
        })
    
    # Buscar items (arquivos e diretórios)
    items_result = await db.execute(
        select(ServerItem).where(ServerItem.server_guid == server.guid)
    )
    items = items_result.scalars().all()
    for item in items:
        export_data["items"].append({
            "id": item.id,
            "share_name": item.share_name,
            "parent_path": item.parent_path,
            "item_type": item.item_type,
            "name": item.name,
            "full_path": item.full_path,
            "size": item.size,
            "modified_at": item.modified_at.isoformat() if item.modified_at else None,
            "access_denied": item.access_denied,
            "has_children": item.has_children,
            "discovered_at": item.discovered_at.isoformat() if item.discovered_at else None
        })
    
    # Buscar arquivos baixados
    files_result = await db.execute(
        select(DownloadedFile).where(DownloadedFile.server_guid == server.guid)
    )
    downloaded_files = files_result.scalars().all()
    for file in downloaded_files:
        export_data["downloaded_files"].append({
            "id": file.id,
            "share_name": file.share_name,
            "file_path": file.file_path,
            "file_name": file.file_name,
            "sanitized_path": file.sanitized_path,
            "local_path": file.local_path,
            "file_size": file.file_size,
            "sha1_hash": file.sha1_hash,
            "mimetype": file.mimetype,
            "downloaded_at": file.downloaded_at.isoformat() if file.downloaded_at else None
        })
    
    # Buscar findings do GitLeaks (por server_id, extracted_server_id ou nome/IP)
    from sqlalchemy import or_, and_
    findings_result = await db.execute(
        select(GitleaksFinding).where(
            or_(
                GitleaksFinding.server_id == server.id,
                GitleaksFinding.extracted_server_id == server.id,
                # Fallback: buscar por nome E IP para findings antigos sem server_id
                and_(
                    GitleaksFinding.server_name == server.name,
                    GitleaksFinding.server_ip == server.ip
                )
            )
        )
    )
    findings = findings_result.scalars().all()
    for finding in findings:
        export_data["gitleaks_findings"].append({
            "id": finding.id,
            "fingerprint": finding.fingerprint,
            "rule_id": finding.rule_id,
            "description": finding.description,
            "match": finding.match,
            "secret": finding.secret,
            "start_line": finding.start_line,
            "end_line": finding.end_line,
            "entropy": finding.entropy,
            "tags": finding.tags,
            "file_path": finding.file_path,
            "original_file": finding.original_file,
            "detection_source": finding.detection_source,
            "extracted_file_id": finding.extracted_file_id,
            "extracted_version": finding.extracted_version,
            "server_name": finding.server_name,
            "server_ip": finding.server_ip,
            "file_name": finding.file_name,
            "server_path": finding.server_path,
            "share_name": finding.share_name,
            "job_id": finding.job_id,
            "scanned_at": finding.scanned_at.isoformat() if finding.scanned_at else None,
            "created_at": finding.created_at.isoformat() if finding.created_at else None
        })
    
    # Mover diretório de storage para storage_deleted
    storage_deleted_base = os.path.join(os.path.dirname(STORAGE_BASE_PATH), "storage_deleted")
    os.makedirs(storage_deleted_base, exist_ok=True)
    
    # Tentar encontrar o diretório do servidor (pode ser por id ou guid)
    storage_path_id = get_server_storage_path(server.id)
    storage_path_guid = get_server_storage_path(server.guid)
    
    source_path = None
    if os.path.exists(storage_path_id):
        source_path = storage_path_id
    elif os.path.exists(storage_path_guid):
        source_path = storage_path_guid
    
    # Nome do diretório destino: {timestamp}_{server_name}_{server_id}
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_name = re.sub(r'[^\w\-]', '_', server.name)[:50]
    dest_dir_name = f"{timestamp}_{safe_name}_{server.id}"
    dest_path = os.path.join(storage_deleted_base, dest_dir_name)
    
    if source_path:
        # Mover diretório
        shutil.move(str(source_path), dest_path)
    else:
        # Se não existe diretório, criar um para salvar o JSON
        os.makedirs(dest_path, exist_ok=True)
    
    # Salvar JSON com dados do servidor
    json_path = os.path.join(dest_path, "server_export.json")
    with open(json_path, 'w', encoding='utf-8') as f:
        json.dump(export_data, f, ensure_ascii=False, indent=2, default=json_serial)
    
    # Excluir dados relacionados do banco
    await db.execute(delete(ServerShare).where(ServerShare.server_guid == server.guid))
    await db.execute(delete(ServerItem).where(ServerItem.server_guid == server.guid))
    await db.execute(delete(DownloadedFile).where(DownloadedFile.server_guid == server.guid))
    await db.execute(delete(FileVersion).where(FileVersion.server_guid == server.guid))
    await db.execute(delete(DownloadJob).where(DownloadJob.server_id == server.id))
    
    # Excluir findings do GitLeaks relacionados ao servidor
    # Usar múltiplos critérios para cobrir todos os casos possíveis
    from sqlalchemy import or_, and_
    await db.execute(
        delete(GitleaksFinding).where(
            or_(
                GitleaksFinding.server_id == server.id,
                GitleaksFinding.extracted_server_id == server.id,
                # Fallback: buscar por nome E IP para findings antigos sem server_id
                and_(
                    GitleaksFinding.server_name == server.name,
                    GitleaksFinding.server_ip == server.ip
                )
            )
        )
    )
    
    await db.execute(delete(Server).where(Server.id == server_id))
    await db.commit()
    
    return {
        "message": "Servidor excluído com sucesso",
        "backup_path": dest_path,
        "export_file": json_path
    }

# ==========================================
# DEPRECATED ENDPOINTS - Use API V2 (/api/v2/...)
# ==========================================

# Server Shares
@api_router.get("/servers/{server_id}/shares", response_model=List[ServerShareResponse], deprecated=True)
async def get_server_shares(
    server_id: int, 
    refresh: bool = False,
    db: AsyncSession = Depends(get_db)
):
    """
    [DEPRECATED] Use GET /api/v2/servers/{server_id}/shares
    
    Obtém compartilhamentos do servidor.
    Se refresh=True ou se shares_count=0, busca via SOAP Shares primeiro.
    Caso contrário, usa dados do cache/banco.
    """
    # Obter server
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Verificar se precisa buscar via SOAP
    should_fetch_soap = refresh or server.shares_count == 0 or not server.verified
    
    if should_fetch_soap:
        try:
            soap_service = await get_default_soap_service(db)
            params = {"s1": server.ip or server.name, "s2": ""}
            result_str = await soap_service.call_soap_operation(db, "Shares", params, refresh)
            
            # Parsear XML e salvar shares
            import xml.etree.ElementTree as ET
            root = ET.fromstring(f"<root>{result_str}</root>")
            
            # Obter shares existentes para preservar flags
            existing_shares_result = await db.execute(
                select(ServerShare).where(ServerShare.server_guid == server.guid)
            )
            existing_shares = {s.share_name: s for s in existing_shares_result.scalars().all()}
            
            shares_found = []
            seen_names = set()  # Evitar duplicados na mesma resposta
            
            for result_elem in root.findall(".//Result"):
                share_name = result_elem.find("name")
                share_type = result_elem.find("type")
                remark = result_elem.find("remark")
                
                if share_name is not None and share_name.text:
                    name_text = share_name.text.strip()
                    
                    # Pular se já vimos este nome (evita duplicados)
                    if name_text in seen_names:
                        continue
                    seen_names.add(name_text)
                    
                    share_data = {
                        "name": name_text,
                        "type": share_type.text.strip() if share_type is not None and share_type.text else "Unknown",
                        "remark": remark.text.strip() if remark is not None and remark.text else ""
                    }
                    shares_found.append(share_data)
                    
                    # Verificar se share já existe
                    if name_text in existing_shares:
                        # Atualizar share existente preservando flags
                        existing_share = existing_shares[name_text]
                        existing_share.share_type = share_data["type"]
                        existing_share.remark = share_data["remark"]
                        # NÃO resetar: children_fetched, has_children, access_denied
                    else:
                        # Adicionar novo share
                        db_share = ServerShare(
                            server_guid=server.guid,
                            share_name=share_data["name"],
                            share_type=share_data["type"],
                            remark=share_data["remark"]
                        )
                        db.add(db_share)
            
            # Remover shares que não existem mais no servidor
            current_share_names = set(s["name"] for s in shares_found)
            for existing_name, existing_share in existing_shares.items():
                if existing_name not in current_share_names:
                    await db.delete(existing_share)
            
            # Atualizar contador e marcar como verificado
            server.shares_count = len(shares_found)
            server.verified = True
            server.last_verified_at = datetime.now(timezone.utc)
            # Atualizar flag has_no_admin_shares
            server.has_no_admin_shares = any(
                not s["name"].endswith('$') for s in shares_found
            )
            await db.commit()
        except Exception as e:
            # Log o erro mas continua retornando os dados do DB
            import logging
            logging.getLogger(__name__).warning(f"Failed to fetch shares via SOAP: {e}")
    
    # Obter shares do banco (ordenado por nome)
    result = await db.execute(
        select(ServerShare).where(ServerShare.server_guid == server.guid).order_by(ServerShare.share_name)
    )
    return result.scalars().all()

# Downloaded Files
@api_router.get("/servers/{server_id}/downloads", response_model=List[DownloadedFileResponse])
async def get_server_downloads(server_id: int, db: AsyncSession = Depends(get_db)):
    # Obter server
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Obter downloads
    result = await db.execute(
        select(DownloadedFile).where(DownloadedFile.server_guid == server.guid)
    )
    return result.scalars().all()

# Update Server (PATCH)
class ServerUpdateRequest(BaseModel):
    ip: Optional[str] = None
    name: Optional[str] = None
    plugin_instance_id: Optional[int] = None
    favorite: Optional[bool] = None
    is_checked: Optional[bool] = None
    plugin_type: Optional[str] = None  # Deprecated
    plugin_config: Optional[dict] = None  # Deprecated

@api_router.patch("/servers/{server_id}")
async def update_server(server_id: int, update_data: ServerUpdateRequest, db: AsyncSession = Depends(get_db)):
    """Atualiza dados do servidor (IP, nome, plugin_instance_id)"""
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    if update_data.ip is not None:
        server.ip = update_data.ip
    if update_data.name is not None:
        server.name = update_data.name
    if update_data.plugin_instance_id is not None:
        server.plugin_instance_id = update_data.plugin_instance_id if update_data.plugin_instance_id else None
    if update_data.is_checked is not None:
        server.is_checked = update_data.is_checked
    if update_data.favorite is not None:
        server.favorite = update_data.favorite
    # Legacy support
    if update_data.plugin_type is not None:
        server.plugin_type = update_data.plugin_type
    if update_data.plugin_config is not None:
        server.plugin_config = update_data.plugin_config
    
    await db.commit()
    await db.refresh(server)
    
    return {"success": True, "message": "Server updated successfully"}

# Server Storage Stats
@api_router.get("/servers/{server_id}/storage-stats")
async def get_server_storage_stats_endpoint(server_id: int, db: AsyncSession = Depends(get_db)):
    # Obter server
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    stats = get_server_storage_stats(server.guid)
    stats["total_size_formatted"] = format_size(stats["total_size"])
    
    for share in stats["shares"]:
        share["size_formatted"] = format_size(share["size"])
    
    return stats


# Update Share flags
class ShareUpdateRequest(BaseModel):
    children_fetched: Optional[bool] = None
    has_children: Optional[bool] = None

@api_router.patch("/servers/{server_id}/shares/{share_name}")
async def update_share(
    server_id: int, 
    share_name: str, 
    update_data: ShareUpdateRequest, 
    db: AsyncSession = Depends(get_db)
):
    """Atualiza flags do share (children_fetched, has_children)"""
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    result = await db.execute(
        select(ServerShare).where(
            ServerShare.server_guid == server.guid,
            ServerShare.share_name == share_name
        )
    )
    share = result.scalar_one_or_none()
    if not share:
        raise HTTPException(status_code=404, detail="Share not found")
    
    if update_data.children_fetched is not None:
        share.children_fetched = update_data.children_fetched
    if update_data.has_children is not None:
        share.has_children = update_data.has_children
    
    await db.commit()
    return {"success": True, "share_name": share_name}


# Server SOAP Operations
@api_router.post("/servers/{server_id}/shares")
async def get_server_shares_soap(server_id: int, db: AsyncSession = Depends(get_db)):
    """Busca compartilhamentos do servidor via SOAP e atualiza o banco"""
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Chamar SOAP Shares
    soap_service = await get_default_soap_service(db)
    params = {"s1": server.ip, "s2": ""}
    
    try:
        result_str = await soap_service.call_soap_operation(db, "Shares", params, False)
        
        # Parsear XML e salvar shares
        import xml.etree.ElementTree as ET
        root = ET.fromstring(result_str)
        
        # Limpar shares antigos antes de adicionar novos (evita duplicação)
        await db.execute(
            delete(ServerShare).where(ServerShare.server_guid == server.guid)
        )
        
        shares = []
        seen_names = set()
        
        for result_elem in root.findall(".//Result"):
            share_name = result_elem.find("name")
            share_type = result_elem.find("type")
            remark = result_elem.find("remark")
            
            if share_name is not None and share_name.text:
                name_text = share_name.text.strip()
                
                if name_text in seen_names:
                    continue
                seen_names.add(name_text)
                
                share_data = {
                    "name": name_text,
                    "type": share_type.text.strip() if share_type is not None and share_type.text else "Unknown",
                    "remark": remark.text.strip() if remark is not None and remark.text else ""
                }
                shares.append(share_data)
                
                db_share = ServerShare(
                    server_guid=server.guid,
                    share_name=share_data["name"],
                    share_type=share_data["type"],
                    remark=share_data["remark"]
                )
                db.add(db_share)
        
        # Atualizar contador e marcar como verificado
        server.shares_count = len(shares)
        server.verified = True
        server.last_verified_at = datetime.now(timezone.utc)
        # Atualizar flag has_no_admin_shares
        server.has_no_admin_shares = any(
            not s["name"].endswith('$') for s in shares
        )
        await db.commit()

        return {
            "success": True,
            "shares": shares,
            "count": len(shares)
        }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@api_router.get("/servers/{server_id}/shares-tree", deprecated=True)
async def get_server_shares_with_children(server_id: int, db: AsyncSession = Depends(get_db)):
    """
    [DEPRECATED] Use GET /api/v2/servers/{server_id}/shares-tree
    
    Retorna os shares do servidor com seus filhos já carregados do banco.
    Útil para reconstruir a árvore ao abrir a página.
    """
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Obter shares
    shares_result = await db.execute(
        select(ServerShare).where(ServerShare.server_guid == server.guid)
    )
    shares = shares_result.scalars().all()
    
    # Obter todos os itens do servidor
    items_result = await db.execute(
        select(ServerItem).where(ServerItem.server_guid == server.guid)
    )
    all_items = items_result.scalars().all()
    
    # Construir dicionário de itens por parent_path
    items_by_parent = {}
    for item in all_items:
        if item.parent_path not in items_by_parent:
            items_by_parent[item.parent_path] = []
        items_by_parent[item.parent_path].append({
            "id": item.id,
            "type": item.item_type,
            "name": item.name,
            "fullPath": item.full_path,
            "size": item.size or "---",
            "modified_at": item.modified_at or "",
            "accessDenied": item.access_denied,
            "errorMessage": item.error_message,
            "hasChildren": item.has_children,
            "childrenFetched": item.children_fetched
        })
    
    # Construir resposta com shares e seus filhos
    shares_with_children = []
    for share in shares:
        share_path = f"\\\\{server.ip}\\{share.share_name}"
        share_data = {
            "id": share.id,
            "share_name": share.share_name,
            "share_type": share.share_type,
            "remark": share.remark,
            "access_denied": share.access_denied,
            "error_message": share.error_message,
            "has_children": share.has_children,
            "children_fetched": share.children_fetched,
            "discovered_at": share.discovered_at.isoformat() if share.discovered_at else None,
            "children": items_by_parent.get(share_path, [])
        }
        shares_with_children.append(share_data)
    
    return {
        "success": True,
        "shares": shares_with_children,
        "items_by_path": items_by_parent,
        "server_ip": server.ip
    }


@api_router.get("/servers/{server_id}/items", deprecated=True)
async def get_server_items_by_path(
    server_id: int, 
    parent_path: str,
    db: AsyncSession = Depends(get_db)
):
    """
    [DEPRECATED] Use GET /api/v2/servers/{server_id}/items
    
    Retorna os itens filhos de um path específico do banco.
    Não faz chamada SOAP, apenas retorna dados em cache.
    """
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Obter itens
    items_result = await db.execute(
        select(ServerItem).where(
            ServerItem.server_guid == server.guid,
            ServerItem.parent_path == parent_path
        )
    )
    items = items_result.scalars().all()
    
    return {
        "success": True,
        "path": parent_path,
        "items": [
            {
                "id": item.id,
                "type": item.item_type,
                "name": item.name,
                "fullPath": item.full_path,
                "size": item.size or "---",
                "modified_at": item.modified_at or "",
                "accessDenied": item.access_denied,
                "errorMessage": item.error_message,
                "hasChildren": item.has_children,
                "childrenFetched": item.children_fetched
            }
            for item in items
        ],
        "count": len(items)
    }


@api_router.post("/servers/{server_id}/browse", deprecated=True)
async def browse_server_directory(
    server_id: int,
    path: str,
    ignore_cache: bool = False,
    share_name: Optional[str] = None,
    db: AsyncSession = Depends(get_db)
):
    """[DEPRECATED] Use POST /api/v2/servers/{server_id}/browse
    
    Lista arquivos e diretórios de um caminho no servidor"""
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Chamar SOAP Exec4
    soap_service = await get_default_soap_service(db)
    params = {"s1": path, "s2": ""}
    
    try:
        result_str = await soap_service.call_soap_operation(db, "Exec4", params, ignore_cache)
        
        # Parsear XML
        import xml.etree.ElementTree as ET
        root = ET.fromstring(result_str)
        
        items = []
        access_denied = False
        error_message = None
        
        for result_elem in root.findall(".//Result"):
            # Verificar se é um erro de acesso negado
            message_elem = result_elem.find("message")
            
            if message_elem is not None and message_elem.text:
                msg_text = message_elem.text.lower()
                if "access" in msg_text and "denied" in msg_text:
                    access_denied = True
                    error_message = message_elem.text
                    
                    # Atualizar status de acesso negado no banco
                    if share_name:
                        await update_directory_access_denied_status(
                            db, server.guid, share_name, path, message_elem.text
                        )
                    
                    continue
            
            item_type = result_elem.find("type")
            name = result_elem.find("name")
            length = result_elem.find("length")
            lastwritetime = result_elem.find("lastwritetime")
            fullname = result_elem.find("fullname")
            
            if name is not None:
                # Parsear o size como número (length vem como long do SOAP)
                size_value = 0
                if length is not None and length.text:
                    try:
                        size_value = int(length.text)
                    except (ValueError, TypeError):
                        size_value = 0
                
                item = {
                    "type": item_type.text if item_type is not None and item_type.text else "Unknown",
                    "name": name.text if name.text else "",
                    "size": size_value,
                    "modified_at": lastwritetime.text if lastwritetime is not None and lastwritetime.text else "",
                    "fullPath": fullname.text if fullname is not None and fullname.text else "",
                    "accessDenied": False
                }
                items.append(item)
        
        # Salvar os itens descobertos no banco de dados
        if share_name and items:
            # Remover itens antigos deste path
            await db.execute(
                delete(ServerItem).where(
                    ServerItem.server_guid == server.guid,
                    ServerItem.parent_path == path
                )
            )
            
            # Adicionar novos itens
            for item in items:
                db_item = ServerItem(
                    server_guid=server.guid,
                    share_name=share_name,
                    parent_path=path,
                    item_type=item["type"],
                    name=item["name"],
                    full_path=item["fullPath"],
                    size=item["size"],
                    modified_at=item["modified_at"],
                    access_denied=item.get("accessDenied", False)
                )
                db.add(db_item)
            await db.commit()
        
        # Atualizar o share com informação de que os filhos foram buscados
        # Só atualizar se for no nível raiz do share
        if share_name:
            is_share_root = path.rstrip('\\').endswith(share_name)
            
            if is_share_root:
                share_result = await db.execute(
                    select(ServerShare).where(
                        ServerShare.server_guid == server.guid,
                        ServerShare.share_name == share_name
                    )
                )
                share = share_result.scalar_one_or_none()
                if share:
                    share.children_fetched = True
                    share.has_children = len(items) > 0
                    if not access_denied:
                        share.access_denied = False
                        share.error_message = None
                    await db.commit()
            else:
                # Atualizar o item pai (diretório) para marcar que seus filhos foram carregados
                parent_item_result = await db.execute(
                    select(ServerItem).where(
                        ServerItem.server_guid == server.guid,
                        ServerItem.full_path == path
                    )
                )
                parent_item = parent_item_result.scalar_one_or_none()
                if parent_item:
                    parent_item.children_fetched = True
                    parent_item.has_children = len(items) > 0
                    await db.commit()
        
        # Marcar como verificado
        if not server.verified:
            server.verified = True
            server.last_verified_at = datetime.now(timezone.utc)
            await db.commit()
        
        return {
            "success": True,
            "path": path,
            "items": items,
            "count": len(items),
            "accessDenied": access_denied,
            "errorMessage": error_message
        }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def update_file_access_denied_status(db: AsyncSession, server_guid: str, share_name: str, file_path: str, error_message: str = None):
    """
    Atualiza o status de acesso negado para um ARQUIVO específico.
    Cria ou atualiza o item no banco de dados.
    """
    # Extrair o caminho do diretório pai
    parent_path = '\\'.join(file_path.rstrip('\\').split('\\')[:-1])
    file_name = file_path.rstrip('\\').split('\\')[-1]
    
    if not parent_path or not file_name:
        return
    
    # Verificar se o item já existe no banco
    result = await db.execute(
        select(ServerItem).where(
            ServerItem.server_guid == server_guid,
            ServerItem.full_path == file_path
        )
    )
    item = result.scalar_one_or_none()
    
    if item:
        # Atualizar item existente
        item.access_denied = True
        item.error_message = error_message or "Acesso negado"
    else:
        # Criar novo item para representar o arquivo com erro
        new_item = ServerItem(
            server_guid=server_guid,
            share_name=share_name,
            parent_path=parent_path,
            item_type="File",
            name=file_name,
            full_path=file_path,
            access_denied=True,
            error_message=error_message or "Acesso negado"
        )
        db.add(new_item)
    
    await db.commit()


async def update_directory_access_denied_status(db: AsyncSession, server_guid: str, share_name: str, dir_path: str, error_message: str = None):
    """
    Atualiza o status de acesso negado para uma PASTA ou SHARE.
    """
    # Verificar se é o nível raiz do share
    is_share_root = dir_path.rstrip('\\').endswith(share_name)
    
    if is_share_root:
        # Atualizar o share
        result = await db.execute(
            select(ServerShare).where(
                ServerShare.server_guid == server_guid,
                ServerShare.share_name == share_name
            )
        )
        share = result.scalar_one_or_none()
        if share:
            share.access_denied = True
            share.error_message = error_message or "Acesso negado"
            await db.commit()
    else:
        # Atualizar o item do diretório
        result = await db.execute(
            select(ServerItem).where(
                ServerItem.server_guid == server_guid,
                ServerItem.full_path == dir_path
            )
        )
        dir_item = result.scalar_one_or_none()
        if dir_item:
            dir_item.access_denied = True
            dir_item.error_message = error_message or "Acesso negado"
            await db.commit()


@api_router.post("/servers/{server_id}/clear-access-denied")
async def clear_access_denied_status(
    server_id: int,
    item_path: str = None,
    item_type: str = "file",  # "file", "directory", "share"
    share_id: int = None,  # ID do share (para evitar problemas com caracteres especiais)
    item_id: int = None,  # ID do item (ServerItem)
    db: AsyncSession = Depends(get_db)
):
    """
    Limpa o status de acesso negado de um item (arquivo, pasta ou share).
    Permite re-testar o acesso.
    Usa IDs ao invés de nomes para evitar problemas com caracteres especiais.
    """
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    if item_type == "share" and share_id:
        # Limpar status do share pelo ID
        result = await db.execute(
            select(ServerShare).where(
                ServerShare.server_guid == server.guid,
                ServerShare.id == share_id
            )
        )
        share = result.scalar_one_or_none()
        if share:
            share.access_denied = False
            share.error_message = None
            share.children_fetched = False  # Permitir re-fetch
            await db.commit()
            return {"success": True, "message": "Status de acesso do share limpo", "share_name": share.share_name}
    elif item_id:
        # Limpar status de arquivo ou diretório pelo ID
        result = await db.execute(
            select(ServerItem).where(
                ServerItem.server_guid == server.guid,
                ServerItem.id == item_id
            )
        )
        item = result.scalar_one_or_none()
        if item:
            item.access_denied = False
            item.error_message = None
            item.children_fetched = False  # Permitir re-fetch
            await db.commit()
            return {"success": True, "message": "Status de acesso do item limpo", "full_path": item.full_path}
    elif item_path:
        # Fallback: buscar pelo path
        result = await db.execute(
            select(ServerItem).where(
                ServerItem.server_guid == server.guid,
                ServerItem.full_path == item_path
            )
        )
        item = result.scalar_one_or_none()
        if item:
            item.access_denied = False
            item.error_message = None
            item.children_fetched = False
            await db.commit()
            return {"success": True, "message": "Status de acesso do item limpo", "full_path": item.full_path}
    
    return {"success": False, "message": "Item não encontrado"}


@api_router.post("/servers/{server_id}/download", deprecated=True)
async def download_server_file(
    server_id: int,
    file_path: str,
    share_name: str,
    expected_size: int = 0,  # Tamanho esperado do arquivo (opcional)
    body: dict = None,  # Body com content_base64 para chunked upload
    db: AsyncSession = Depends(get_db)
):
    """[DEPRECATED] Use POST /api/v2/servers/{server_id}/download
    
    Baixa um arquivo do servidor via SOAP com versionamento"""
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Verificar se recebeu content_base64 do body (chunked upload)
    content_base64_from_body = body.get("content_base64") if body else None
    
    if content_base64_from_body:
        # Usar conteúdo já baixado em chunks
        content_base64 = content_base64_from_body
    else:
        # Chamar SOAP Exec5 (sempre passar l1=0 e l2=0 para download completo)
        soap_service = await get_default_soap_service(db)
        params = {"s1": file_path, "s2": "", "l1": 0, "l2": 0}
        
        try:
            result_str = await soap_service.call_soap_operation(db, "Exec5", params, False)
            
            # Função para verificar se é mensagem de erro e atualizar o DB
            async def check_download_error_and_update(text):
                if not text:
                    return
                text_lower = text.lower()
                if 'is denied' in text_lower or ('access' in text_lower and 'denied' in text_lower):
                    # Atualizar status no banco antes de lançar exceção
                    await update_file_access_denied_status(db, server.guid, share_name, file_path, "Acesso negado ao arquivo")
                    raise HTTPException(status_code=403, detail="Acesso negado ao arquivo")
                elif 'could not find' in text_lower or ('not found' in text_lower and 'file' in text_lower):
                    raise HTTPException(status_code=404, detail="Arquivo não encontrado")
                elif 'at System.' in text:
                    # Erro genérico do .NET - stack trace
                    error_line = text.split('\n')[0] if '\n' in text else text[:200]
                    raise HTTPException(status_code=500, detail=f"Erro no servidor: {error_line}")
            
            # Verificar erro no texto bruto primeiro
            await check_download_error_and_update(result_str)
            
            # Extrair conteúdo base64 do XML
            import xml.etree.ElementTree as ET
            
            content_base64 = ""
            
            # Tentar parsear como XML
            try:
                root = ET.fromstring(result_str)
                
                # Buscar Exec5Result em qualquer namespace
                exec5_result = root.find(".//Exec5Result")
                
                if exec5_result is None:
                    exec5_result = root.find(".//{http://test/}Exec5Result")
                
                if exec5_result is None:
                    for elem in root.iter():
                        if 'Exec5Result' in elem.tag:
                            exec5_result = elem
                            break
                
                if exec5_result is not None and exec5_result.text:
                    result_text = exec5_result.text.strip()
                    
                    # Verificar se é mensagem de erro
                    await check_download_error_and_update(result_text)
                    
                    content_base64 = result_text
                else:
                    fallback_text = root.text.strip() if root.text else ""
                    await check_download_error_and_update(fallback_text)
                    content_base64 = fallback_text
                    
            except HTTPException:
                raise  # Re-raise HTTPException
            except ET.ParseError:
                content_base64 = result_str.strip()
        except HTTPException:
            raise  # Re-raise HTTPException
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
    
    # Processar o conteúdo (comum para ambos os casos)
    try:
        # Verificar se arquivo está vazio
        if not content_base64:
            # Se o tamanho esperado é 0, criar arquivo vazio
            if expected_size == 0:
                content_base64 = ""  # Arquivo vazio
            else:
                raise Exception("Arquivo vazio ou não encontrado")
        
        # Calcular SHA1 do novo conteúdo (para vazio será hash de string vazia)
        from storage_utils import save_downloaded_file, calculate_sha1_from_base64, save_empty_file
        new_sha1 = calculate_sha1_from_base64(content_base64)
        
        # Verificar se já existe uma versão deste arquivo
        result = await db.execute(
            select(FileVersion).where(
                FileVersion.server_guid == server.guid,
                FileVersion.file_path == file_path,
                FileVersion.is_current.is_(True)
            )
        )
        current_version = result.scalar_one_or_none()
        
        if current_version:
            # Arquivo já existe - verificar se mudou
            if current_version.sha1_hash == new_sha1:
                # Mesmo arquivo - apenas atualizar data
                current_version.created_at = datetime.now(timezone.utc)
                
                # Atualizar downloaded_file também
                result = await db.execute(
                    select(DownloadedFile).where(
                        DownloadedFile.server_guid == server.guid,
                        DownloadedFile.file_path == file_path
                    ).order_by(DownloadedFile.downloaded_at.desc())
                )
                downloaded_file = result.scalar_one_or_none()
                if downloaded_file:
                    downloaded_file.downloaded_at = datetime.now(timezone.utc)
                
                await db.commit()
                
                return {
                    "success": True,
                    "file_path": file_path,
                    "sha1_hash": new_sha1,
                    "status": "unchanged",
                    "message": "Arquivo sem alteração",
                    "version": current_version.version_number,
                    "size": current_version.file_size,
                    "size_formatted": format_size(current_version.file_size) if current_version.file_size else "N/A"
                }
            else:
                # Arquivo mudou - criar nova versão
                new_version_number = current_version.version_number + 1
                
                # Marcar versão atual como não-atual
                current_version.is_current = False
                
                # Obter share_id
                from database import ServerShare
                share_result = await db.execute(
                    select(ServerShare).where(
                        ServerShare.server_guid == server.guid,
                        ServerShare.share_name == share_name
                    )
                )
                share = share_result.scalar_one_or_none()
                
                if not share:
                    # Criar share se não existir
                    share = ServerShare(
                        server_id=server.id,
                        server_guid=server.guid,
                        share_name=share_name,
                        access_denied=False,
                        has_children=True,
                        children_fetched=False
                    )
                    db.add(share)
                    await db.flush()
                    # Atualizar flag has_no_admin_shares se a nova share não termina em $
                    if not share_name.endswith('$'):
                        server.has_no_admin_shares = True

                share_id = share.id

                # Criar nova versão no banco primeiro (para obter o ID)
                new_file_version = FileVersion(
                    server_guid=server.guid,
                    share_name=share_name,
                    file_path=file_path,
                    version_number=new_version_number,
                    sha1_hash="",
                    file_size=0,
                    mimetype=None,
                    local_path="",
                    is_current=True
                )
                db.add(new_file_version)
                await db.flush()
                
                # Salvar arquivo usando estrutura padrão
                from storage_utils import save_file_with_standard_path
                
                if content_base64:
                    file_content = base64.b64decode(content_base64)
                else:
                    file_content = b''
                
                full_path, sanitized_path, sha1_hash, file_size = save_file_with_standard_path(
                    server.guid,
                    share_id,
                    new_file_version.id,
                    file_content
                )
                
                # Calcular mimetype
                mimetype = get_file_mimetype(str(full_path))
                
                # Atualizar a versão com os dados corretos
                new_file_version.sha1_hash = sha1_hash
                new_file_version.file_size = file_size
                new_file_version.mimetype = mimetype
                new_file_version.local_path = sanitized_path
                
                # Atualizar downloaded_file principal
                result = await db.execute(
                    select(DownloadedFile).where(
                        DownloadedFile.server_guid == server.guid,
                        DownloadedFile.file_path == file_path
                    ).order_by(DownloadedFile.downloaded_at.desc())
                )
                downloaded_file = result.scalar_one_or_none()
                if downloaded_file:
                    downloaded_file.sha1_hash = sha1_hash
                    downloaded_file.file_size = file_size
                    downloaded_file.sanitized_path = sanitized_path
                    downloaded_file.local_path = str(full_path)
                    downloaded_file.mimetype = mimetype
                    downloaded_file.downloaded_at = datetime.now(timezone.utc)
                
                await db.commit()
                
                return {
                    "success": True,
                    "file_path": file_path,
                    "sanitized_path": sanitized_path,
                    "sha1_hash": sha1_hash,
                    "status": "updated",
                    "message": "Arquivo atualizado",
                    "version": new_version_number,
                    "previous_version": current_version.version_number,
                    "size": file_size,
                    "size_formatted": format_size(file_size)
                }
        else:
            # Primeiro download - criar versão 1
            # Primeiro obter ou criar share para ter o share_id
            from database import ServerShare
            share_result = await db.execute(
                select(ServerShare).where(
                    ServerShare.server_guid == server.guid,
                    ServerShare.share_name == share_name
                )
            )
            share = share_result.scalar_one_or_none()
            
            if not share:
                # Criar share se não existir
                share = ServerShare(
                    server_id=server.id,
                    server_guid=server.guid,
                    share_name=share_name,
                    access_denied=False,
                    has_children=True,
                    children_fetched=False
                )
                db.add(share)
                await db.flush()  # Obter o ID do share
                # Atualizar flag has_no_admin_shares se a nova share não termina em $
                if not share_name.endswith('$'):
                    server.has_no_admin_shares = True
            
            share_id = share.id
            
            # Criar primeira versão no banco primeiro (para obter o ID)
            new_file_version = FileVersion(
                server_guid=server.guid,
                share_name=share_name,
                file_path=file_path,
                version_number=1,
                sha1_hash="",  # Será atualizado
                file_size=0,
                mimetype=None,
                local_path="",  # Será atualizado
                is_current=True
            )
            db.add(new_file_version)
            await db.flush()  # Obter o ID da versão
            
            # Agora salvar o arquivo usando a estrutura padrão
            from storage_utils import save_file_with_standard_path, get_standard_relative_path
            
            if content_base64:
                file_content = base64.b64decode(content_base64)
            else:
                file_content = b''
            
            full_path, sanitized_path, sha1_hash, file_size = save_file_with_standard_path(
                server.guid,
                share_id,
                new_file_version.id,
                file_content
            )
            
            # Calcular mimetype
            mimetype = get_file_mimetype(str(full_path))
            
            # Atualizar a versão com os dados corretos
            new_file_version.sha1_hash = sha1_hash
            new_file_version.file_size = file_size
            new_file_version.mimetype = mimetype
            new_file_version.local_path = sanitized_path
            
            # Salvar registro principal
            downloaded_file = DownloadedFile(
                server_guid=server.guid,
                server_id=server.id,
                share_name=share_name,
                file_path=file_path,
                file_name=os.path.basename(file_path),
                sanitized_path=sanitized_path,
                local_path=str(full_path),
                file_size=file_size,
                sha1_hash=sha1_hash,
                mimetype=mimetype
            )
            db.add(downloaded_file)
            
            # Atualizar contador
            server.downloaded_files_count += 1
            await db.commit()
            
            return {
                "success": True,
                "file_path": file_path,
                "sanitized_path": sanitized_path,
                "sha1_hash": sha1_hash,
                "status": "new",
                "message": "Arquivo sincronizado",
                "version": 1,
                "size": file_size,
                "size_formatted": format_size(file_size)
            }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@api_router.post("/servers/{server_id}/download-chunk", deprecated=True)
async def download_server_file_chunk(
    server_id: int,
    file_path: str,
    share_name: str,
    offset: int = 0,
    chunk_size: int = 512000,  # 512KB default
    db: AsyncSession = Depends(get_db)
):
    """[DEPRECATED] Use POST /api/v2/servers/{server_id}/download-chunk
    
    Baixa um chunk de arquivo do servidor via SOAP Exec5 com offset e tamanho"""
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Chamar SOAP Exec5 com offset (l1) e tamanho (l2)
    soap_service = await get_default_soap_service(db)
    params = {"s1": file_path, "s2": "", "l1": offset, "l2": chunk_size}
    
    try:
        result_str = await soap_service.call_soap_operation(db, "Exec5", params, False)
        
        # Extrair conteúdo base64 do XML
        import xml.etree.ElementTree as ET
        
        content_base64 = ""
        
        # Tentar parsear como XML
        try:
            root = ET.fromstring(result_str)
            
            # Buscar Exec5Result em qualquer namespace
            exec5_result = root.find(".//Exec5Result")
            
            if exec5_result is None:
                exec5_result = root.find(".//{http://test/}Exec5Result")
            
            if exec5_result is None:
                for elem in root.iter():
                    if 'Exec5Result' in elem.tag:
                        exec5_result = elem
                        break
            
            # Função para verificar se é mensagem de erro e atualizar DB
            async def check_error_message_and_update(text):
                if not text:
                    return
                text_lower = text.lower()
                if 'is denied' in text_lower or ('access' in text_lower and 'denied' in text_lower):
                    # Atualizar status no banco antes de lançar exceção
                    await update_file_access_denied_status(db, server.guid, share_name, file_path, "Acesso negado ao arquivo")
                    raise HTTPException(status_code=403, detail="Acesso negado ao arquivo")
                elif 'could not find' in text_lower or ('not found' in text_lower and 'file' in text_lower):
                    raise HTTPException(status_code=404, detail="Arquivo não encontrado")
                elif 'at System.' in text:
                    # Erro genérico do .NET - stack trace
                    error_line = text.split('\n')[0] if '\n' in text else text[:200]
                    raise HTTPException(status_code=500, detail=f"Erro no servidor: {error_line}")
            
            # Verificar também o texto bruto do resultado para erros
            await check_error_message_and_update(result_str)
            
            if exec5_result is not None and exec5_result.text:
                result_text = exec5_result.text.strip()
                
                # Verificar erro ANTES de decodificar (erro vem em texto claro)
                await check_error_message_and_update(result_text)
                
                content_base64 = result_text
            else:
                # Tentar extrair texto de qualquer elemento filho ou do root
                fallback_text = root.text.strip() if root.text else ""
                await check_error_message_and_update(fallback_text)
                content_base64 = fallback_text
                
        except HTTPException:
            raise  # Re-raise HTTPException
        except ET.ParseError:
            content_base64 = result_str.strip()
        
        # Tentar decodificar base64
        import base64
        try:
            chunk_data = base64.b64decode(content_base64) if content_base64 else b""
            
            # Verificar erro DEPOIS de decodificar (caso o conteúdo decodificado seja texto de erro)
            if chunk_data:
                try:
                    decoded_text = chunk_data.decode('utf-8', errors='ignore')
                    if 'is denied' in decoded_text.lower() or 'at System.' in decoded_text:
                        # É uma mensagem de erro, não conteúdo válido
                        if 'denied' in decoded_text.lower():
                            await update_file_access_denied_status(db, server.guid, share_name, file_path, "Acesso negado ao arquivo")
                            raise HTTPException(status_code=403, detail="Acesso negado ao arquivo")
                        else:
                            error_line = decoded_text.split('\n')[0] if '\n' in decoded_text else decoded_text[:200]
                            raise HTTPException(status_code=500, detail=f"Erro no servidor: {error_line}")
                except UnicodeDecodeError:
                    pass  # Conteúdo binário válido
        except HTTPException:
            raise
        except Exception:
            # Se falhar o decode base64, pode ser mensagem de erro em texto claro
            if 'denied' in content_base64.lower() or 'at System.' in content_base64:
                if 'denied' in content_base64.lower():
                    await update_file_access_denied_status(db, server.guid, share_name, file_path, "Acesso negado ao arquivo")
                    raise HTTPException(status_code=403, detail="Acesso negado ao arquivo")
                else:
                    error_line = content_base64.split('\n')[0] if '\n' in content_base64 else content_base64[:200]
                    raise HTTPException(status_code=500, detail=f"Erro no servidor: {error_line}")
            chunk_data = b""
        
        actual_chunk_size = len(chunk_data)
        
        # É último chunk se: recebeu menos bytes que o solicitado OU recebeu 0 bytes
        is_last = actual_chunk_size < chunk_size or actual_chunk_size == 0
        
        return {
            "success": True,
            "offset": offset,
            "chunk_size": actual_chunk_size,
            "content_base64": content_base64,
            "is_last_chunk": is_last
        }
    
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@api_router.get("/servers/{server_id}/file-versions")
async def get_file_versions(
    server_id: int,
    file_path: str,
    db: AsyncSession = Depends(get_db)
):
    """Retorna todas as versões de um arquivo"""
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    result = await db.execute(
        select(FileVersion).where(
            FileVersion.server_guid == server.guid,
            FileVersion.file_path == file_path
        ).order_by(FileVersion.version_number.desc())
    )
    versions = result.scalars().all()
    
    return [
        {
            "id": v.id,
            "version_number": v.version_number,
            "sha1_hash": v.sha1_hash,
            "file_size": v.file_size,
            "local_path": v.local_path,
            "is_current": v.is_current,
            "created_at": v.created_at
        }
        for v in versions
    ]


@api_router.post("/servers/{server_id}/file-versions/{version_id}/set-current")
async def set_version_as_current(
    server_id: int,
    version_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Define uma versão específica como a versão atual"""
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Obter a versão solicitada
    result = await db.execute(
        select(FileVersion).where(
            FileVersion.id == version_id,
            FileVersion.server_guid == server.guid
        )
    )
    target_version = result.scalar_one_or_none()
    if not target_version:
        raise HTTPException(status_code=404, detail="Version not found")
    
    # Desmarcar todas as versões do mesmo arquivo como não-atuais
    await db.execute(
        update(FileVersion).where(
            FileVersion.server_guid == server.guid,
            FileVersion.file_path == target_version.file_path
        ).values(is_current=False)
    )
    
    # Marcar a versão alvo como atual
    target_version.is_current = True
    
    # Atualizar downloaded_file
    result = await db.execute(
        select(DownloadedFile).where(
            DownloadedFile.server_guid == server.guid,
            DownloadedFile.file_path == target_version.file_path
        )
    )
    downloaded_file = result.scalar_one_or_none()
    if downloaded_file:
        downloaded_file.sha1_hash = target_version.sha1_hash
        downloaded_file.file_size = target_version.file_size
        downloaded_file.sanitized_path = target_version.local_path
    
    await db.commit()
    
    return {
        "success": True,
        "message": f"Versão {target_version.version_number} definida como atual",
        "version": target_version.version_number
    }


@api_router.get("/servers/{server_id}/file-content")
async def get_file_content(
    server_id: int,
    file_path: str,
    share_name: str,
    db: AsyncSession = Depends(get_db)
):
    """Lê o conteúdo de um arquivo sincronizado"""
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Verificar se o arquivo foi sincronizado
    result = await db.execute(
        select(DownloadedFile).where(
            DownloadedFile.server_guid == server.guid,
            DownloadedFile.file_path == file_path
        )
    )
    downloaded = result.scalar_one_or_none()
    if not downloaded:
        raise HTTPException(status_code=404, detail="Arquivo não sincronizado")
    
    # Verificar se sanitized_path existe
    sanitized_path = downloaded.sanitized_path
    if not sanitized_path:
        # Gerar sanitized_path dinamicamente se não existir no registro
        # Isso pode acontecer com registros antigos
        from storage_utils import sanitize_path_component
        
        # Sanitizar o file_path
        path_to_sanitize = file_path
        # Remover prefixo UNC se existir
        if path_to_sanitize.startswith('\\\\'):
            parts = path_to_sanitize.split('\\')
            if len(parts) > 4:
                path_to_sanitize = '\\'.join(parts[4:])
            else:
                path_to_sanitize = parts[-1] if parts else 'unknown_file'
        
        # Converter barras e sanitizar
        sanitized_path = path_to_sanitize.replace('\\', '/').lstrip('/')
        sanitized_path = sanitized_path.replace('$', '_').replace(':', '_')
        
        import logging
        logging.warning(f"Generated sanitized_path for file_path={file_path}: {sanitized_path}")
    
    # Ler o conteúdo do arquivo
    from storage_utils import get_file_path
    full_path = get_file_path(server.guid, share_name, sanitized_path)
    
    import logging
    logging.info(f"get_file_content: file_path={file_path}, sanitized_path={sanitized_path}, full_path={full_path}")
    
    try:
        import os
        if not os.path.exists(full_path):
            raise HTTPException(status_code=404, detail=f"Arquivo não encontrado no storage: {full_path}")
        
        # Ler arquivo em modo binário primeiro para detectar BOM
        with open(full_path, 'rb') as f:
            raw_content = f.read()
        
        # Detectar e remover BOM UTF-8 se presente
        has_bom = False
        if raw_content.startswith(b'\xef\xbb\xbf'):
            has_bom = True
            raw_content = raw_content[3:]  # Remover BOM
        
        # Decodificar como UTF-8
        try:
            content = raw_content.decode('utf-8')
        except UnicodeDecodeError:
            # Tentar outras codificações comuns
            try:
                content = raw_content.decode('latin-1')
            except UnicodeDecodeError:
                content = raw_content.decode('utf-8', errors='replace')
        
        return {
            "success": True,
            "content": content,
            "file_path": file_path,
            "size": len(content),
            "has_bom": has_bom,
            "encoding": "UTF-8 with BOM" if has_bom else "UTF-8"
        }
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        logging.error(f"Error reading file {full_path}: {traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=f"Erro ao ler arquivo: {str(e)}")


class CertificateInfoRequest(BaseModel):
    file_path: str
    share_name: str
    password: str = None


@api_router.post("/servers/{server_id}/certificate-info")
async def get_certificate_info(
    server_id: int,
    request: CertificateInfoRequest,
    db: AsyncSession = Depends(get_db)
):
    """Retorna informações detalhadas de um certificado digital"""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives.serialization import pkcs12
    import os
    
    file_path = request.file_path
    share_name = request.share_name
    password = request.password
    
    # Debug: verificar valor real da senha
    print(f"DEBUG password: repr={repr(password)}, type={type(password)}, bool={bool(password)}")
    
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Buscar arquivo baixado
    result = await db.execute(
        select(DownloadedFile).where(
            DownloadedFile.server_guid == server.guid,
            DownloadedFile.file_path == file_path
        ).order_by(DownloadedFile.downloaded_at.desc())
    )
    downloaded = result.scalar_one_or_none()
    if not downloaded:
        raise HTTPException(status_code=404, detail="Arquivo não sincronizado")
    
    from storage_utils import get_file_path
    full_path = get_file_path(server.guid, share_name, downloaded.sanitized_path)
    
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="Arquivo não encontrado no storage")
    
    # Ler arquivo
    with open(full_path, 'rb') as f:
        cert_data = f.read()
    
    ext = file_path.lower().split('.')[-1]
    certificates = []
    private_key = None  # Inicializar para evitar erro em arquivos não-PFX
    private_key_info = None
    used_password = None
    
    try:
        # PFX/P12 - Certificado com chave privada
        if ext in ['pfx', 'p12']:
            
            # Função auxiliar para tentar abrir PFX com senha
            def try_open_pfx(pwd_str, context=""):
                print(f"DEBUG try_open_pfx CALLED: context={context}, pwd_str={repr(pwd_str)}")
                pwd_display = "None" if pwd_str is None else ("empty" if pwd_str == "" else f"***({len(pwd_str)} chars)")
                try:
                    pwd = pwd_str.encode() if pwd_str else None
                    print(f"DEBUG try_open_pfx: calling load_key_and_certificates with pwd={'None' if pwd is None else '***'}")
                    pk, cert, additional = pkcs12.load_key_and_certificates(
                        cert_data, pwd, default_backend()
                    )
                    print(f"DEBUG try_open_pfx: pk={pk is not None}, cert={cert is not None}, additional={additional is not None and len(additional) if additional else 0}")
                    
                    # Verificar se temos pelo menos um certificado (principal ou additional)
                    has_any_cert = cert is not None or (additional and len(additional) > 0)
                    
                    if has_any_cert:
                        # Para log, mostrar o CN do certificado principal ou do primeiro additional
                        log_cert = cert if cert else (additional[0] if additional else None)
                        subject_cn = None
                        if log_cert:
                            for attr in log_cert.subject:
                                if attr.oid._name == 'commonName':
                                    subject_cn = attr.value
                                    break
                        print(f"PFX SUCCESS [{context}]: password={pwd_display}, CN={subject_cn}, main_cert={cert is not None}, additional={len(additional) if additional else 0}")
                        return pk, cert, additional, pwd_str
                    else:
                        print(f"PFX FAILED [{context}]: password={pwd_display}, error=Nenhum certificado encontrado no arquivo")
                        return None, None, None, None
                except Exception as e:
                    error_msg = str(e)
                    print(f"DEBUG try_open_pfx: exception caught: {error_msg[:100]}")
                    # Simplificar mensagem de erro comum
                    if "mac verify failure" in error_msg.lower() or "bad decrypt" in error_msg.lower():
                        print(f"PFX FAILED [{context}]: password={pwd_display}, error=Senha incorreta")
                    else:
                        print(f"PFX FAILED [{context}]: password={pwd_display}, error={error_msg[:100]}")
                    return None, None, None, None
            
            # 1. Primeiro, verificar se já temos a senha salva para este arquivo
            existing_pwd = await db.execute(
                select(PfxPassword).where(
                    PfxPassword.server_guid == server.guid,
                    PfxPassword.file_path == file_path
                )
            )
            existing_pwd = existing_pwd.scalar_one_or_none()
            
            private_key = None
            certificate = None
            additional_certs = None
            
            print(f"PFX OPEN: file={file_path}, user_password={'Yes' if password and len(str(password)) > 0 else 'No'}, saved_password={'Yes' if existing_pwd else 'No'}")
            
            # 0. Primeiro, tentar sem senha (alguns PFX não têm senha)
            if not certificate:
                private_key, certificate, additional_certs, used_password = try_open_pfx(None, "no-password")
                if certificate:
                    used_password = ""  # Sem senha
            
            # 1. Se não funcionou, tentar senha salva
            if not certificate and existing_pwd:
                private_key, certificate, additional_certs, used_password = try_open_pfx(existing_pwd.password, "saved-password")
            
            # 2. Se não funcionou e uma senha foi fornecida, tentar essa
            print(f"DEBUG user-password check: certificate={certificate}, password={repr(password)}, len_check={len(str(password)) if password else 0}")
            print(f"DEBUG conditions: not_cert={not certificate}, has_pwd={bool(password)}, len_ok={len(str(password)) > 0 if password else False}")
            if not certificate and password and len(str(password)) > 0:
                print("DEBUG: Entering user-provided password block")
                private_key, certificate, additional_certs, used_password = try_open_pfx(password, "user-provided")
                
                # Se funcionou, salvar a senha
                if certificate:
                    subject_cn = None
                    for attr in certificate.subject:
                        if attr.oid._name == 'commonName':
                            subject_cn = attr.value
                            break
                    
                    if existing_pwd:
                        existing_pwd.password = password
                        existing_pwd.subject_cn = subject_cn
                    else:
                        new_pwd = PfxPassword(
                            server_guid=server.guid,
                            file_path=file_path,
                            password=password,
                            subject_cn=subject_cn
                        )
                        db.add(new_pwd)
                    await db.commit()
            
            # 3. Se não funcionou, tentar brute-force com senhas conhecidas
            has_any_cert = certificate is not None or (additional_certs and len(additional_certs) > 0)
            if not has_any_cert:
                known_passwords = await db.execute(
                    select(PfxPassword.password).where(
                        PfxPassword.server_guid == server.guid
                    ).distinct()
                )
                known_passwords = [p[0] for p in known_passwords.fetchall()]
                
                print(f"PFX BRUTEFORCE: trying {len(known_passwords)} known passwords")
                for idx, known_pwd in enumerate(known_passwords):
                    private_key, certificate, additional_certs, used_password = try_open_pfx(known_pwd, f"bruteforce-{idx+1}")
                    has_any_cert = certificate is not None or (additional_certs and len(additional_certs) > 0)
                    if has_any_cert:
                        # Salvar a senha que funcionou
                        log_cert = certificate if certificate else additional_certs[0]
                        subject_cn = None
                        for attr in log_cert.subject:
                            if attr.oid._name == 'commonName':
                                subject_cn = attr.value
                                break
                        
                        if existing_pwd:
                            existing_pwd.password = known_pwd
                            existing_pwd.subject_cn = subject_cn
                        else:
                            new_pwd = PfxPassword(
                                server_guid=server.guid,
                                file_path=file_path,
                                password=known_pwd,
                                subject_cn=subject_cn
                            )
                            db.add(new_pwd)
                        await db.commit()
                        break
            
            # 4. Se ainda não funcionou, pedir senha
            has_any_cert = certificate is not None or (additional_certs and len(additional_certs) > 0)
            if not has_any_cert:
                # Buscar senhas conhecidas para sugestão
                known_passwords = await db.execute(
                    select(PfxPassword.password, PfxPassword.subject_cn).where(
                        PfxPassword.server_guid == server.guid
                    ).distinct()
                )
                known_list = [{"password": p[0], "subject_cn": p[1]} for p in known_passwords.fetchall()]
                
                return {
                    "type": "pfx",
                    "error": "Certificado protegido por senha",
                    "requires_password": True,
                    "message": "Forneça a senha para visualizar o certificado",
                    "known_passwords": len(known_list),
                    "file_path": file_path
                }
            
            # Adicionar certificado principal (se existir)
            if certificate:
                certificates.append(certificate)
            # Adicionar certificados adicionais (se existirem)
            if additional_certs:
                certificates.extend(additional_certs)
            
            if private_key:
                private_key_info = {
                    "has_private_key": True,
                    "key_type": type(private_key).__name__,
                    "key_size": getattr(private_key, 'key_size', None)
                }
        
        # PEM - Pode conter múltiplos certificados
        elif ext in ['pem', 'crt', 'cer']:
            # Tentar como PEM primeiro
            try:
                # Verificar se é PEM (texto)
                if b'-----BEGIN' in cert_data:
                    # Extrair todos os certificados PEM
                    pem_certs = []
                    current_cert = []
                    in_cert = False
                    
                    for line in cert_data.decode('utf-8', errors='replace').split('\n'):
                        if '-----BEGIN CERTIFICATE-----' in line:
                            in_cert = True
                            current_cert = [line]
                        elif '-----END CERTIFICATE-----' in line:
                            current_cert.append(line)
                            pem_certs.append('\n'.join(current_cert))
                            in_cert = False
                            current_cert = []
                        elif in_cert:
                            current_cert.append(line)
                    
                    for pem_cert in pem_certs:
                        cert = x509.load_pem_x509_certificate(pem_cert.encode(), default_backend())
                        certificates.append(cert)
                else:
                    # Tentar como DER
                    cert = x509.load_der_x509_certificate(cert_data, default_backend())
                    certificates.append(cert)
            except Exception:
                # Tentar como DER
                cert = x509.load_der_x509_certificate(cert_data, default_backend())
                certificates.append(cert)
        
        # DER - Certificado binário
        elif ext == 'der':
            cert = x509.load_der_x509_certificate(cert_data, default_backend())
            certificates.append(cert)
        
        # P7B/P7C - PKCS#7 (cadeia de certificados)
        elif ext in ['p7b', 'p7c']:
            from cryptography.hazmat.primitives.serialization import pkcs7
            try:
                certs = pkcs7.load_pem_pkcs7_certificates(cert_data)
            except Exception:
                certs = pkcs7.load_der_pkcs7_certificates(cert_data)
            certificates.extend(certs)
        
        # Extrair informações dos certificados
        cert_infos = []
        private_key_cert_index = None  # Índice do certificado que possui a chave privada
        
        # Se temos uma chave privada, identificar qual certificado corresponde
        if private_key:
            try:
                # Obter a chave pública da chave privada
                private_key_public = private_key.public_key()
                private_key_public_bytes = private_key_public.public_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PublicFormat.SubjectPublicKeyInfo
                )
                
                # Comparar com cada certificado
                for i, cert in enumerate(certificates):
                    try:
                        cert_public_bytes = cert.public_key().public_bytes(
                            encoding=serialization.Encoding.PEM,
                            format=serialization.PublicFormat.SubjectPublicKeyInfo
                        )
                        if cert_public_bytes == private_key_public_bytes:
                            private_key_cert_index = i
                            print(f"DEBUG: Private key matches certificate index {i}")
                            break
                    except Exception as e:
                        print(f"DEBUG: Error comparing cert {i}: {e}")
                        continue
            except Exception as e:
                print(f"DEBUG: Error getting private key public: {e}")
        
        for i, cert in enumerate(certificates):
            # Extrair Subject
            subject_parts = {}
            for attr in cert.subject:
                name = attr.oid._name
                subject_parts[name] = attr.value
            
            # Extrair Issuer
            issuer_parts = {}
            for attr in cert.issuer:
                name = attr.oid._name
                issuer_parts[name] = attr.value
            
            # Extrair extensões
            extensions = []
            for ext_obj in cert.extensions:
                ext_info = {
                    "name": ext_obj.oid._name,
                    "critical": ext_obj.critical
                }
                
                # Processar algumas extensões conhecidas
                try:
                    if ext_obj.oid._name == 'subjectAltName':
                        san_values = []
                        for name in ext_obj.value:
                            san_values.append(f"{type(name).__name__}: {name.value}")
                        ext_info["values"] = san_values
                    elif ext_obj.oid._name == 'keyUsage':
                        usages = []
                        ku = ext_obj.value
                        if ku.digital_signature:
                            usages.append("Digital Signature")
                        if ku.key_encipherment:
                            usages.append("Key Encipherment")
                        if ku.content_commitment:
                            usages.append("Content Commitment")
                        if ku.data_encipherment:
                            usages.append("Data Encipherment")
                        if ku.key_agreement:
                            usages.append("Key Agreement")
                        if ku.key_cert_sign:
                            usages.append("Key Cert Sign")
                        if ku.crl_sign:
                            usages.append("CRL Sign")
                        ext_info["values"] = usages
                    elif ext_obj.oid._name == 'extendedKeyUsage':
                        eku_values = [oid._name for oid in ext_obj.value]
                        ext_info["values"] = eku_values
                    elif ext_obj.oid._name == 'basicConstraints':
                        bc = ext_obj.value
                        ext_info["values"] = {
                            "ca": bc.ca,
                            "path_length": bc.path_length
                        }
                except Exception:
                    ext_info["values"] = str(ext_obj.value)
                
                extensions.append(ext_info)
            
            # Informações da chave pública
            public_key = cert.public_key()
            public_key_info = {
                "algorithm": type(public_key).__name__,
                "key_size": getattr(public_key, 'key_size', None)
            }
            
            cert_info = {
                "index": i + 1,
                "has_private_key": i == private_key_cert_index,  # Indica se este certificado possui a chave privada
                "version": cert.version.name,
                "serial_number": format(cert.serial_number, 'X'),
                "serial_number_decimal": str(cert.serial_number),
                "subject": subject_parts,
                "subject_str": cert.subject.rfc4514_string(),
                "issuer": issuer_parts,
                "issuer_str": cert.issuer.rfc4514_string(),
                "not_valid_before": cert.not_valid_before_utc.isoformat(),
                "not_valid_after": cert.not_valid_after_utc.isoformat(),
                "is_expired": datetime.now(timezone.utc) > cert.not_valid_after_utc,
                "days_until_expiry": (cert.not_valid_after_utc - datetime.now(timezone.utc)).days,
                "is_self_signed": cert.subject == cert.issuer,
                "signature_algorithm": cert.signature_algorithm_oid._name,
                "public_key": public_key_info,
                "extensions": extensions,
                "fingerprint_sha1": cert.fingerprint(hashes.SHA1()).hex(':').upper(),
                "fingerprint_sha256": cert.fingerprint(hashes.SHA256()).hex(':').upper()
            }
            
            cert_infos.append(cert_info)
        
        # Ordenar certificados: primeiro os que têm chave privada
        cert_infos_sorted = sorted(cert_infos, key=lambda x: (not x.get('has_private_key', False), x.get('index', 0)))
        
        # Reindexar após ordenação
        for i, cert in enumerate(cert_infos_sorted):
            cert['index'] = i + 1
        
        result = {
            "type": ext,
            "file_path": file_path,
            "total_certificates": len(cert_infos_sorted),
            "private_key": private_key_info,
            "certificates": cert_infos_sorted
        }
        
        # Incluir senha usada se for PFX
        if used_password is not None:
            result["password_used"] = used_password
        
        return result
        
    except Exception as e:
        return {
            "type": ext,
            "error": str(e),
            "file_path": file_path
        }


# Endpoint de teste para demonstrar o Beautify (apenas para desenvolvimento)
@api_router.get("/test/xml-sample")
async def get_xml_sample():
    """Retorna um XML de exemplo para testar o Beautify"""
    xml_content = '''<?xml version="1.0" encoding="UTF-8"?><configuration><appSettings><add key="DatabaseServer" value="192.168.1.100"/><add key="DatabaseName" value="MyApp"/><add key="Timeout" value="30"/></appSettings><connectionStrings><add name="DefaultConnection" connectionString="Server=localhost;Database=mydb;User=admin;Password=secret123;"/></connectionStrings><!-- This is a comment --><system.web><compilation debug="true" targetFramework="4.8"/><httpRuntime targetFramework="4.8"/></system.web></configuration>'''
    return {"content": xml_content, "filename": "config.xml"}


@api_router.get("/servers/{server_id}/file-download")
async def download_file_to_client(
    server_id: int,
    file_path: str,
    share_name: str,
    db: AsyncSession = Depends(get_db)
):
    """Baixa um arquivo sincronizado para o cliente"""
    from fastapi.responses import FileResponse
    import os
    
    # Obter servidor
    result = await db.execute(select(Server).where(Server.id == server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Verificar se o arquivo foi sincronizado
    result = await db.execute(
        select(DownloadedFile).where(
            DownloadedFile.server_guid == server.guid,
            DownloadedFile.file_path == file_path
        )
    )
    downloaded = result.scalar_one_or_none()
    if not downloaded:
        raise HTTPException(status_code=404, detail="Arquivo não sincronizado")
    
    # Obter caminho do arquivo
    from storage_utils import get_file_path
    full_path = get_file_path(server.guid, share_name, downloaded.sanitized_path)
    
    if not os.path.exists(full_path):
        raise HTTPException(status_code=404, detail="Arquivo não encontrado no storage")
    
    # Extrair nome do arquivo
    filename = os.path.basename(file_path)
    
    return FileResponse(
        path=full_path,
        filename=filename,
        media_type='application/octet-stream'
    )


# ==================== DOWNLOAD JOBS ENDPOINTS ====================

@api_router.get("/downloads/stats")
async def get_download_stats(db: AsyncSession = Depends(get_db_readonly)):
    """Retorna estatísticas dos jobs de download (contagens por status e tamanho total)"""
    from sqlalchemy import func

    result = await db.execute(
        select(DownloadJob.status, func.count(DownloadJob.id))
        .group_by(DownloadJob.status)
    )
    status_counts = dict(result.all())

    # Calcular tamanho total dos arquivos baixados
    size_result = await db.execute(
        select(func.coalesce(func.sum(DownloadedFile.file_size), 0))
    )
    total_size_bytes = size_result.scalar() or 0

    return {
        "total": sum(status_counts.values()),
        "pending": status_counts.get('pending', 0),
        "downloading": status_counts.get('downloading', 0),
        "completed": status_counts.get('completed', 0),
        "failed": status_counts.get('failed', 0),
        "paused": status_counts.get('paused', 0),
        "cancelled": status_counts.get('cancelled', 0),
        "skipped": status_counts.get('skipped', 0),
        "total_size_bytes": total_size_bytes
    }


@api_router.get("/downloads")
async def get_download_jobs(
    server_id: Optional[int] = None,
    status: Optional[str] = None,
    limit: Optional[int] = None,
    active_first: bool = False,
    db: AsyncSession = Depends(get_db_readonly)
):
    """Lista jobs de download, opcionalmente filtrado por servidor e status
    
    Args:
        server_id: Filtrar por servidor específico
        status: Filtrar por status (pode ser múltiplos separados por vírgula)
        limit: Limitar quantidade de resultados
        active_first: Ordenar jobs ativos (downloading, pending) primeiro
    """
    from sqlalchemy import case
    
    if active_first:
        # Ordenar: ativos primeiro (downloading=1, pending=2), depois por data
        status_order = case(
            (DownloadJob.status == 'downloading', 1),
            (DownloadJob.status == 'pending', 2),
            else_=3
        )
        query = select(DownloadJob).order_by(status_order, desc(DownloadJob.created_at))
    else:
        query = select(DownloadJob).order_by(desc(DownloadJob.created_at))
    
    if server_id:
        query = query.where(DownloadJob.server_id == server_id)
    
    # Filtrar por status (pode ser múltiplos separados por vírgula)
    if status:
        status_list = [s.strip() for s in status.split(',')]
        query = query.where(DownloadJob.status.in_(status_list))
    
    if limit:
        query = query.limit(limit)
    
    result = await db.execute(query)
    jobs = result.scalars().all()
    
    return [
        {
            "id": job.id,
            "server_id": job.server_id,
            "server_name": job.server_name,
            "server_ip": job.server_ip,
            "share_name": job.share_name,
            "file_path": job.file_path,
            "file_name": job.file_name,
            "file_size": job.file_size,
            "downloaded_bytes": job.downloaded_bytes,
            "total_bytes": job.total_bytes,
            "progress": job.progress,
            "status": job.status,
            "error_message": job.error_message,
            "skip_reason": job.skip_reason,
            "priority": job.priority,
            "max_file_size_bytes": job.max_file_size_bytes,
            "max_depth": job.max_depth,
            "is_directory": job.is_directory,
            "created_at": job.created_at.isoformat() if job.created_at else None,
            "started_at": job.started_at.isoformat() if job.started_at else None,
            "completed_at": job.completed_at.isoformat() if job.completed_at else None,
        }
        for job in jobs
    ]




class CreateDownloadJobRequest(BaseModel):
    server_id: int
    share_name: str
    file_path: str
    file_name: Optional[str] = None
    file_size: Optional[int] = None
    priority: int = 0
    force: bool = False  # Forçar download mesmo se exceder limite de tamanho
    max_file_size_bytes: Optional[int] = None  # Limite de tamanho (null = sem limite)
    max_depth: Optional[int] = None  # Limite de profundidade para diretórios
    is_directory: bool = False  # Se é um diretório


@api_router.post("/downloads")
async def create_download_job(
    request: CreateDownloadJobRequest,
    db: AsyncSession = Depends(get_db)
):
    """Cria um novo job de download"""
    # Obter informações do servidor
    result = await db.execute(select(Server).where(Server.id == request.server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Verificar se já existe um job para este arquivo
    existing = await db.execute(
        select(DownloadJob).where(
            DownloadJob.server_id == request.server_id,
            DownloadJob.file_path == request.file_path,
            DownloadJob.status.in_(['pending', 'downloading'])
        )
    )
    existing_job = existing.scalar_one_or_none()
    if existing_job:
        status_msg = "pendente" if existing_job.status == 'pending' else "em download"
        raise HTTPException(
            status_code=400, 
            detail=f"Este arquivo já está na fila de downloads ({status_msg})"
        )
    
    # Extrair nome do arquivo do path
    file_name = request.file_name or request.file_path.split('\\')[-1]
    
    # Verificar se deve ser ignorado por tamanho
    status = 'pending'
    skip_reason = None
    if not request.force and request.max_file_size_bytes and request.file_size:
        if request.file_size > request.max_file_size_bytes:
            status = 'skipped'
            skip_reason = f"Arquivo excede limite de {request.max_file_size_bytes / (1024*1024):.1f}MB"
    
    # Criar o job
    job = DownloadJob(
        server_id=request.server_id,
        server_name=server.name,
        server_ip=server.ip,
        share_name=request.share_name,
        file_path=request.file_path,
        file_name=file_name,
        file_size=request.file_size,
        priority=request.priority,
        status=status,
        skip_reason=skip_reason,
        max_file_size_bytes=request.max_file_size_bytes,
        max_depth=request.max_depth,
        is_directory=request.is_directory
    )
    
    db.add(job)
    await db.commit()
    await db.refresh(job)
    
    return {"success": True, "job_id": job.id, "status": status}


class CreateBatchDownloadRequest(BaseModel):
    server_id: int
    share_name: str
    files: List[dict]  # Lista de {file_path, file_name, file_size}
    max_file_size_bytes: Optional[int] = None  # Limite de tamanho por arquivo
    max_depth: Optional[int] = None  # Limite de profundidade
    apply_filters: bool = True  # Se False, ignora filtros de tamanho e extensão


async def get_ignored_extensions(db: AsyncSession) -> List[str]:
    """Obtém a lista de extensões ignoradas das configurações"""
    result = await db.execute(select(AppSettings).where(AppSettings.key == 'ignored_extensions'))
    setting = result.scalar_one_or_none()
    if setting and setting.value:
        return [ext.strip().lower() for ext in setting.value.split(',') if ext.strip()]
    return []


def should_skip_by_extension(file_name: str, ignored_extensions: List[str]) -> bool:
    """Verifica se o arquivo deve ser ignorado pela extensão"""
    if not ignored_extensions:
        return False
    file_lower = file_name.lower()
    for ext in ignored_extensions:
        if file_lower.endswith(ext):
            return True
    return False


@api_router.post("/downloads/batch")
async def create_batch_download_jobs(
    request: CreateBatchDownloadRequest,
    db: AsyncSession = Depends(get_db)
):
    """Cria múltiplos jobs de download em lote"""
    from sqlalchemy.orm import Session
    
    # Obter informações do servidor
    result = await db.execute(select(Server).where(Server.id == request.server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Obter extensões ignoradas (apenas se aplicar filtros)
    ignored_extensions = []
    if request.apply_filters:
        ignored_extensions = await get_ignored_extensions(db)
    
    created = 0
    skipped = 0
    skipped_by_extension = 0
    
    jobs_to_add = []
    
    for file_info in request.files:
        file_path = file_info.get('file_path') or file_info.get('fullPath') or file_info.get('path')
        file_name = file_info.get('file_name') or file_info.get('name') or (file_path.split('\\')[-1] if file_path else None)
        file_size = file_info.get('file_size') or file_info.get('size')
        
        # Validar que file_path existe
        if not file_path:
            skipped += 1
            continue
        
        # Verificar se já existe
        existing = await db.execute(
            select(DownloadJob).where(
                DownloadJob.server_id == request.server_id,
                DownloadJob.file_path == file_path,
                DownloadJob.status.in_(['pending', 'downloading'])
            )
        )
        if existing.scalar_one_or_none():
            skipped += 1
            continue
        
        # Verificar extensão ignorada (apenas se aplicar filtros)
        if request.apply_filters and should_skip_by_extension(file_name, ignored_extensions):
            skipped_by_extension += 1
            continue
        
        # Verificar tamanho máximo (apenas se aplicar filtros)
        status = 'pending'
        skip_reason = None
        if request.apply_filters and request.max_file_size_bytes and file_size and file_size > request.max_file_size_bytes:
            status = 'skipped'
            skip_reason = f"Arquivo excede limite de {request.max_file_size_bytes / (1024*1024):.1f}MB"
        
        job = DownloadJob(
            server_id=request.server_id,
            server_name=server.name,
            server_ip=server.ip,
            share_name=request.share_name,
            file_path=file_path,
            file_name=file_name,
            file_size=file_size,
            status=status,
            skip_reason=skip_reason,
            max_file_size_bytes=request.max_file_size_bytes,
            max_depth=request.max_depth
        )
        jobs_to_add.append(job)
        created += 1
    
    # Adicionar todos os jobs de uma vez
    for job in jobs_to_add:
        db.add(job)
    
    await db.commit()
    
    return {
        "success": True, 
        "created": created, 
        "skipped": skipped,
        "skipped_by_extension": skipped_by_extension
    }


class ScanDirectoryRequest(BaseModel):
    server_id: int
    share_name: str
    path: str
    max_depth: Optional[int] = 5
    max_file_size_bytes: Optional[int] = None
    apply_filters: bool = True  # Se False, ignora filtros de tamanho e extensão
    critical_only: bool = False  # Se True, busca apenas arquivos críticos


@api_router.post("/downloads/scan")
async def scan_directory_for_download(
    request: ScanDirectoryRequest,
    db: AsyncSession = Depends(get_db)
):
    """
    Inicia um scan de diretório para download em massa.
    O scanner irá listar recursivamente os arquivos e adicionar à fila de downloads.
    """
    from directory_scanner import queue_directory_scan
    
    # Verificar se o servidor existe
    result = await db.execute(select(Server).where(Server.id == request.server_id))
    server = result.scalar_one_or_none()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    # Adicionar à fila de scan
    await queue_directory_scan(
        server_id=request.server_id,
        share_name=request.share_name,
        path=request.path,
        max_depth=request.max_depth,
        max_file_size_bytes=request.max_file_size_bytes,
        apply_filters=request.apply_filters,
        critical_only=request.critical_only
    )
    
    scan_type = "crítica" if request.critical_only else "normal"
    return {
        "success": True,
        "message": f"Scan {scan_type} iniciado para {request.path}",
        "max_depth": request.max_depth,
        "apply_filters": request.apply_filters,
        "critical_only": request.critical_only
    }


@api_router.get("/scans")
async def get_scan_jobs(limit: Optional[int] = None):
    """Lista todos os scan jobs (pendentes e recentes)
    
    Args:
        limit: Limitar quantidade de resultados
    """
    from directory_scanner import get_scanner
    scanner = get_scanner()
    jobs = await scanner.get_scan_jobs()
    
    if limit:
        # Ordenar: ativos primeiro, depois limitar
        active_statuses = ['scanning', 'pending']
        active = [j for j in jobs if j.get('status') in active_statuses]
        inactive = [j for j in jobs if j.get('status') not in active_statuses]
        jobs = (active + inactive)[:limit]
    
    return jobs


@api_router.post("/scans/{scan_id}/cancel")
async def cancel_scan_job(scan_id: str):
    """Cancela um scan job específico"""
    from directory_scanner import get_scanner
    scanner = get_scanner()
    success = await scanner.cancel_scan(scan_id)
    if not success:
        raise HTTPException(status_code=404, detail="Scan job não encontrado ou já finalizado")
    return {"success": True}


@api_router.post("/scans/cancel-all")
async def cancel_all_scan_jobs():
    """Cancela todos os scan jobs pendentes"""
    from directory_scanner import get_scanner
    scanner = get_scanner()
    count = await scanner.cancel_all_scans()
    return {"success": True, "cancelled": count}


@api_router.post("/scans/clear-finished")
async def clear_finished_scan_jobs():
    """Limpa scans finalizados (completed, cancelled, failed)"""
    from directory_scanner import get_scanner
    scanner = get_scanner()
    count = await scanner.clear_finished_scans()
    return {"success": True, "cleared": count}


@api_router.post("/downloads/{job_id}/cancel")
async def cancel_download_job(
    job_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Cancela um job de download e limpa arquivos temporários"""
    result = await db.execute(select(DownloadJob).where(DownloadJob.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status in ['completed', 'cancelled']:
        raise HTTPException(status_code=400, detail="Job já finalizado")

    job.status = 'cancelled'
    job.completed_at = datetime.now(timezone.utc)

    # Limpar segmentos do DB
    from database import DownloadSegment
    await db.execute(
        delete(DownloadSegment).where(DownloadSegment.job_id == job_id)
    )
    await db.commit()

    # Limpar arquivos temporários do disco
    try:
        from storage_utils import cleanup_temp_files
        cleanup_temp_files(job_id)
    except Exception:
        pass

    return {"success": True}


@api_router.post("/downloads/cancel-all")
async def cancel_all_download_jobs(db: AsyncSession = Depends(get_db)):
    """Cancela todos os jobs pendentes/em andamento e limpa temp files"""
    # Buscar IDs dos jobs que serão cancelados para limpar temp files
    result = await db.execute(
        select(DownloadJob.id)
        .where(DownloadJob.status.in_(['pending', 'downloading', 'paused']))
    )
    job_ids = [row[0] for row in result.all()]

    await db.execute(
        update(DownloadJob)
        .where(DownloadJob.status.in_(['pending', 'downloading', 'paused']))
        .values(status='cancelled', completed_at=datetime.now(timezone.utc))
    )

    # Limpar segmentos do DB
    if job_ids:
        from database import DownloadSegment
        await db.execute(
            delete(DownloadSegment).where(DownloadSegment.job_id.in_(job_ids))
        )

    await db.commit()

    # Limpar arquivos temporários do disco
    try:
        from storage_utils import cleanup_temp_files
        for job_id in job_ids:
            cleanup_temp_files(job_id)
    except Exception:
        pass

    return {"success": True}


@api_router.post("/downloads/{job_id}/pause")
async def pause_download_job(
    job_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Pausa um job de download em andamento"""
    result = await db.execute(select(DownloadJob).where(DownloadJob.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status not in ['downloading', 'pending']:
        raise HTTPException(status_code=400, detail="Apenas jobs em andamento ou pendentes podem ser pausados")

    job.status = 'paused'
    await db.commit()

    return {"success": True}


@api_router.post("/downloads/{job_id}/resume")
async def resume_download_job(
    job_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Retoma um job de download pausado"""
    result = await db.execute(select(DownloadJob).where(DownloadJob.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")

    if job.status != 'paused':
        raise HTTPException(status_code=400, detail="Apenas jobs pausados podem ser retomados")

    job.status = 'pending'
    job.error_message = None
    job.started_at = None
    job.completed_at = None
    await db.commit()

    return {"success": True}


@api_router.post("/downloads/{job_id}/force")
async def force_download_job(
    job_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Força download de um job que foi ignorado"""
    result = await db.execute(select(DownloadJob).where(DownloadJob.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    if job.status != 'skipped':
        raise HTTPException(status_code=400, detail="Apenas jobs ignorados podem ser forçados")
    
    job.status = 'pending'
    job.skip_reason = None
    await db.commit()
    
    return {"success": True}


@api_router.post("/downloads/{job_id}/retry")
async def retry_download_job(
    job_id: int,
    db: AsyncSession = Depends(get_db)
):
    """Reinicia um job que falhou"""
    result = await db.execute(select(DownloadJob).where(DownloadJob.id == job_id))
    job = result.scalar_one_or_none()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    
    if job.status != 'failed':
        raise HTTPException(status_code=400, detail="Apenas jobs com falha podem ser reiniciados")
    
    job.status = 'pending'
    job.error_message = None
    job.downloaded_bytes = 0
    job.progress = 0
    job.started_at = None
    job.completed_at = None
    await db.commit()
    
    return {"success": True}


@api_router.post("/downloads/clear-finished")
async def clear_finished_jobs(db: AsyncSession = Depends(get_db)):
    """Remove jobs concluídos, falhos, cancelados e ignorados"""
    import logging
    logger = logging.getLogger(__name__)
    
    # Primeiro contar quantos serão removidos
    count_result = await db.execute(
        select(DownloadJob).where(
            DownloadJob.status.in_(['completed', 'failed', 'cancelled', 'skipped'])
        )
    )
    jobs_to_delete = count_result.scalars().all()
    logger.info(f"Clearing {len(jobs_to_delete)} finished jobs with statuses: {[j.status for j in jobs_to_delete]}")
    
    # Deletar apenas jobs finalizados (NÃO pending ou downloading)
    await db.execute(
        delete(DownloadJob).where(
            DownloadJob.status.in_(['completed', 'failed', 'cancelled', 'skipped'])
        )
    )
    await db.commit()
    
    return {"success": True, "deleted": len(jobs_to_delete)}


@api_router.post("/downloads/retry-all-failed")
async def retry_all_failed_jobs(db: AsyncSession = Depends(get_db)):
    """Recoloca todos os downloads e scans falhados na fila"""
    from sqlalchemy import update
    from database import ScanJob
    
    # Atualizar todos os download jobs falhados para 'queued'
    download_result = await db.execute(
        update(DownloadJob)
        .where(DownloadJob.status == 'failed')
        .values(
            status='queued',
            progress=0,
            downloaded_bytes=0,
            error_message=None,
            started_at=None,
            completed_at=None
        )
    )
    
    # Atualizar todos os scan jobs falhados para 'pending'
    scan_result = await db.execute(
        update(ScanJob)
        .where(ScanJob.status == 'failed')
        .values(
            status='pending',
            processed_files=0,
            queued_files=0,
            error_message=None,
            started_at=None,
            completed_at=None
        )
    )
    
    await db.commit()
    
    total_requeued = download_result.rowcount + scan_result.rowcount
    
    return {
        "success": True, 
        "requeued": total_requeued,
        "downloads_requeued": download_result.rowcount,
        "scans_requeued": scan_result.rowcount,
        "message": f"{total_requeued} jobs recolocados na fila ({download_result.rowcount} downloads, {scan_result.rowcount} scans)"
    }


# =====================
# App Settings Endpoints
# =====================

@api_router.get("/settings")
async def get_all_settings(db: AsyncSession = Depends(get_db)):
    """Obtém todas as configurações"""
    result = await db.execute(select(AppSettings))
    settings = result.scalars().all()
    
    return {
        setting.key: {
            "value": setting.value,
            "description": setting.description,
            "updated_at": setting.updated_at.isoformat() if setting.updated_at else None
        }
        for setting in settings
    }


@api_router.get("/settings/{key}")
async def get_setting(key: str, db: AsyncSession = Depends(get_db)):
    """Obtém uma configuração específica"""
    result = await db.execute(select(AppSettings).where(AppSettings.key == key))
    setting = result.scalar_one_or_none()
    
    if not setting:
        raise HTTPException(status_code=404, detail="Setting not found")
    
    return {
        "key": setting.key,
        "value": setting.value,
        "description": setting.description,
        "updated_at": setting.updated_at.isoformat() if setting.updated_at else None
    }


class UpdateSettingRequest(BaseModel):
    value: str


@api_router.put("/settings/{key}")
async def update_setting(key: str, request: UpdateSettingRequest, db: AsyncSession = Depends(get_db)):
    """Atualiza uma configuração"""
    result = await db.execute(select(AppSettings).where(AppSettings.key == key))
    setting = result.scalar_one_or_none()

    if not setting:
        # Upsert: cria a configuração se ainda não existir no banco
        setting = AppSettings(key=key, value=request.value, updated_at=datetime.now(timezone.utc))
        db.add(setting)
    else:
        setting.value = request.value
        setting.updated_at = datetime.now(timezone.utc)
    await db.commit()
    
    # Se for configuração de downloads simultâneos, atualizar o worker
    if key == 'max_simultaneous_downloads':
        from download_worker import get_worker
        import asyncio
        worker = get_worker()
        worker.semaphore = asyncio.Semaphore(int(request.value))
    
    return {"success": True, "key": key, "value": request.value}


class UpdateMultipleSettingsRequest(BaseModel):
    settings: dict


@api_router.put("/settings")
async def update_multiple_settings(request: UpdateMultipleSettingsRequest, db: AsyncSession = Depends(get_db)):
    """Atualiza múltiplas configurações (cria as que ainda não existem)"""
    for key, value in request.settings.items():
        result = await db.execute(select(AppSettings).where(AppSettings.key == key))
        setting = result.scalar_one_or_none()

        if setting:
            setting.value = str(value)
            setting.updated_at = datetime.now(timezone.utc)
        else:
            # Upsert: cria a configuração se ainda não existir no banco
            db.add(AppSettings(
                key=key,
                value=str(value),
                updated_at=datetime.now(timezone.utc)
            ))

    await db.commit()
    
    # Atualizar worker se necessário
    if 'max_simultaneous_downloads' in request.settings:
        from download_worker import get_worker
        import asyncio
        worker = get_worker()
        worker.semaphore = asyncio.Semaphore(int(request.settings['max_simultaneous_downloads']))

    # User-Agent global mudou -> invalida o cache do helper HTTP externo.
    if 'http_user_agent' in request.settings:
        try:
            import external_http
            external_http.invalidate_ua_cache()
        except Exception:  # noqa: BLE001
            pass

    return {"success": True}


# ---------------------------------------------------------------------------
# Branding (logo / favicon) - upload e servir arquivos enviados pelo usuário
# ---------------------------------------------------------------------------
# Diretório persistente mapeado no host como ./shadowindex_data
BRANDING_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "branding")

# Tipos de arquivo aceitos por "kind"
_BRANDING_KINDS = {
    "logo": {
        "setting_key": "ui_logo_url",
        "content_types": {
            "image/svg+xml": ".svg", "image/png": ".png", "image/jpeg": ".jpg",
            "image/gif": ".gif", "image/webp": ".webp", "image/x-icon": ".ico",
            "image/vnd.microsoft.icon": ".ico",
        },
    },
    "favicon": {
        "setting_key": "ui_favicon_url",
        "content_types": {
            "image/x-icon": ".ico", "image/vnd.microsoft.icon": ".ico",
            "image/png": ".png", "image/svg+xml": ".svg", "image/gif": ".gif",
        },
    },
}


def _find_branding_file(kind: str):
    """Retorna o caminho do arquivo de branding existente para o kind, ou None."""
    if not os.path.isdir(BRANDING_DIR):
        return None
    for name in os.listdir(BRANDING_DIR):
        if name.startswith(f"{kind}."):
            return os.path.join(BRANDING_DIR, name)
    return None


@api_router.post("/branding/{kind}")
async def upload_branding(
    kind: str,
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
):
    """Faz upload de uma logo ou favicon. O arquivo é salvo em ./shadowindex_data/branding
    e a configuração correspondente passa a apontar para o endpoint que serve o arquivo."""
    import shutil

    if kind not in _BRANDING_KINDS:
        raise HTTPException(status_code=400, detail="Tipo inválido. Use 'logo' ou 'favicon'.")

    allowed = _BRANDING_KINDS[kind]["content_types"]
    ext = allowed.get((file.content_type or "").lower())
    if not ext:
        # fallback pela extensão do nome do arquivo
        _, name_ext = os.path.splitext(file.filename or "")
        if name_ext.lower() in set(allowed.values()):
            ext = name_ext.lower()
    if not ext:
        raise HTTPException(
            status_code=400,
            detail=f"Formato não suportado para {kind}. Aceitos: {', '.join(sorted(set(allowed.values())))}",
        )

    os.makedirs(BRANDING_DIR, exist_ok=True)

    # Remove arquivos antigos do mesmo kind (evita múltiplas extensões)
    existing = _find_branding_file(kind)
    if existing and os.path.isfile(existing):
        try:
            os.remove(existing)
        except OSError:
            pass

    dest = os.path.join(BRANDING_DIR, f"{kind}{ext}")
    with open(dest, "wb") as out:
        shutil.copyfileobj(file.file, out)

    # Atualiza a setting para apontar para o arquivo servido (com cache-bust)
    import time as _time
    served_url = f"/api/branding/{kind}?v={int(_time.time())}"
    setting_key = _BRANDING_KINDS[kind]["setting_key"]
    result = await db.execute(select(AppSettings).where(AppSettings.key == setting_key))
    setting = result.scalar_one_or_none()
    if setting:
        setting.value = served_url
        setting.updated_at = datetime.now(timezone.utc)
        await db.commit()

    return {"success": True, "kind": kind, "url": served_url}


@api_router.get("/branding/{kind}")
async def get_branding(kind: str):
    """Serve o arquivo de logo/favicon enviado pelo usuário."""
    from fastapi.responses import FileResponse

    if kind not in _BRANDING_KINDS:
        raise HTTPException(status_code=400, detail="Tipo inválido.")

    path = _find_branding_file(kind)
    if not path or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Arquivo não encontrado.")

    return FileResponse(path)


# ---------------------------------------------------------------------------
# Tools: Trocar senha de domínio (MS-SAMR ChangePasswordUser2)
# Funciona mesmo quando a conta exige troca de senha (STATUS_PASSWORD_MUST_CHANGE),
# pois usa uma sessão NULL ao pipe SAMR conhecendo a senha atual.
# ---------------------------------------------------------------------------
class ChangeDomainPasswordRequest(BaseModel):
    domain: Optional[str] = None
    username: Optional[str] = None  # opcional p/ kerberos (derivado do ccache)
    # "Senha atual" pode ser informada de três formas (use apenas uma):
    current_password: Optional[str] = None  # senha em texto
    ntlm_hash: Optional[str] = None         # hash NTLM (LM:NT ou apenas NT)
    ccache: Optional[str] = None            # ticket Kerberos (ccache) em base64
    new_password: str
    target: Optional[str] = None  # DC/host alvo; se vazio, usa o domínio
    kdc_host: Optional[str] = None  # KDC/DC para Kerberos (default = target/domínio)


def _split_ntlm_hash(ntlm_hash: str):
    """Separa um hash NTLM 'LM:NT' (ou apenas 'NT') em (lmhash, nthash) hexadecimais."""
    ntlm_hash = (ntlm_hash or "").strip()
    if ":" in ntlm_hash:
        lmhash, nthash = ntlm_hash.split(":", 1)
    else:
        lmhash, nthash = "", ntlm_hash
    return lmhash.strip(), nthash.strip()


def _do_change_domain_password(target: str, username: str, new_password: str,
                               old_password: str = "", old_lmhash: str = "", old_nthash: str = ""):
    """Executa a troca de senha via MS-SAMR (bloqueante). Deve rodar em thread.

    Aceita a senha atual como texto (old_password) OU como hash NTLM
    (old_lmhash/old_nthash em hexadecimal).
    """
    from impacket.dcerpc.v5 import transport, samr

    stringbinding = r'ncacn_np:%s[\pipe\samr]' % target
    rpctransport = transport.DCERPCTransportFactory(stringbinding)
    rpctransport.set_dport(445)
    if hasattr(rpctransport, 'set_connect_timeout'):
        rpctransport.set_connect_timeout(15)
    # Sessão NULL: a conta pode não conseguir autenticar (senha expirada/deve trocar)
    if hasattr(rpctransport, 'set_credentials'):
        rpctransport.set_credentials('', '', '', '', '', None, None)

    dce = rpctransport.get_dce_rpc()
    dce.connect()
    try:
        dce.bind(samr.MSRPC_UUID_SAMR)
        # serverName NULL, userName = sAMAccountName
        # Quando old_lmhash/old_nthash são informados, o impacket usa os hashes
        # em vez de derivá-los da senha em texto.
        samr.hSamrUnicodeChangePasswordUser2(
            dce, '\x00', username, old_password, new_password, old_lmhash, old_nthash
        )
    finally:
        try:
            dce.disconnect()
        except Exception:
            pass


def _do_change_domain_password_kerberos(target: str, domain: str, username: str,
                                        new_password: str, ccache_b64: str, kdc_host: str = None):
    """Troca a senha via protocolo Kerberos Change-Password (RFC 3244 / kpasswd),
    usando um ticket ccache como autenticação. Bloqueante: rodar em thread.
    """
    import base64
    import os as _os
    import tempfile
    from impacket.krb5 import kpasswd as kp
    from impacket.krb5.ccache import CCache
    from impacket.krb5.kerberosv5 import getKerberosTGS
    from impacket.krb5.asn1 import TGS_REP
    from kerberos_utils import assert_ccache_valid

    # Verifica a validade do ticket ANTES de qualquer tentativa de rede
    assert_ccache_valid(ccache_b64)

    try:
        raw = base64.b64decode(ccache_b64, validate=False)
    except Exception as e:
        raise ValueError(f"Não foi possível decodificar o ccache (base64): {e}")

    fd, path = tempfile.mkstemp(prefix="shadowindex_", suffix=".ccache")
    prev = _os.environ.get("KRB5CCNAME")
    try:
        with _os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        _os.environ["KRB5CCNAME"] = path

        # Extrai domínio/usuário e procura por um ticket para kadmin/changepw
        cc_domain, cc_username, TGT, TGS = CCache.parseFile(
            domain or "", username or "", target="kadmin/changepw"
        )
        realm = (domain or cc_domain or "").upper()
        user = username or cc_username
        if not realm:
            raise ValueError("Não foi possível determinar o domínio (realm) a partir do ccache.")
        if not user:
            raise ValueError("Não foi possível determinar o usuário a partir do ccache.")

        kdc = (kdc_host or target or realm)

        if TGS is not None:
            # ccache já continha um ST para kadmin/changepw
            tgs_rep, cipher, session_key = TGS["KDC_REP"], TGS["cipher"], TGS["sessionKey"]
        elif TGT is not None:
            # Solicita um ST para kadmin/changepw a partir do TGT
            tgt_rep, cipher, session_key = TGT["KDC_REP"], TGT["cipher"], TGT["sessionKey"]
            server_name = kp.Principal("kadmin/changepw", type=kp.PrincipalNameType.NT_PRINCIPAL.value)
            tgs_rep, cipher, _old_sk, session_key = getKerberosTGS(
                server_name, realm, kdc, tgt_rep, cipher, session_key
            )
        else:
            raise ValueError("O ccache informado não contém um TGT nem um TGS utilizável.")

        decoded = kp.decoder.decode(tgs_rep, asn1Spec=TGS_REP())[0]
        ticket = kp.Ticket()
        ticket.from_asn1(decoded["ticket"])

        sub_key = kp.Key(cipher.enctype, kp.get_random_bytes(cipher.keysize))
        user_name = kp.Principal(user, type=kp.PrincipalNameType.NT_PRINCIPAL.value)
        request = kp.createKPasswdRequest(
            user_name, realm, new_password, ticket, cipher, session_key, sub_key
        )
        reply = kp.sendReceive(request, realm, kdc, kp.KRB5_KPASSWD_PORT)
        success, _result_code, result_message, message = kp.decodeKPasswdReply(reply, cipher, sub_key)
        if not success:
            err = result_message + ((": " + message) if message else "")
            raise kp.KPasswdError(err)
    finally:
        try:
            _os.unlink(path)
        except OSError:
            pass
        if prev is None:
            _os.environ.pop("KRB5CCNAME", None)
        else:
            _os.environ["KRB5CCNAME"] = prev


@api_router.post("/tools/change-domain-password")
async def change_domain_password(request: ChangeDomainPasswordRequest):
    """Troca a senha de uma conta de domínio conhecendo a "senha atual",
    que pode ser informada como senha em texto, hash NTLM ou ticket ccache (Kerberos).
    """
    import asyncio as _asyncio

    username = (request.username or "").strip()
    # Aceita formatos DOMINIO\\usuario ou usuario@dominio no campo usuário
    domain = (request.domain or "").strip()
    if "\\" in username:
        dpart, username = username.split("\\", 1)
        domain = domain or dpart
    elif "@" in username:
        username, dpart = username.split("@", 1)
        domain = domain or dpart

    # Determina o método de autenticação ("senha atual")
    ccache = (request.ccache or "").strip()
    ntlm_hash = (request.ntlm_hash or "").strip()
    current_password = request.current_password or ""
    methods = [bool(ccache), bool(ntlm_hash), bool(current_password)]
    if sum(methods) > 1:
        raise HTTPException(
            status_code=422,
            detail="Informe apenas uma forma de senha atual: senha, hash NTLM ou ticket ccache.",
        )
    is_kerberos = bool(ccache)
    is_ntlm = bool(ntlm_hash)

    # Usuário é obrigatório, exceto no Kerberos (pode ser derivado do ccache)
    if not username and not is_kerberos:
        raise HTTPException(status_code=422, detail="Usuário é obrigatório.")
    if not any(methods):
        raise HTTPException(
            status_code=422,
            detail="Informe a senha atual, um hash NTLM ou um ticket ccache.",
        )
    if not request.new_password:
        raise HTTPException(status_code=422, detail="Nova senha é obrigatória.")
    if current_password and request.new_password == current_password:
        raise HTTPException(status_code=422, detail="A nova senha deve ser diferente da atual.")

    # Alvo: DC informado ou o próprio domínio (que normalmente resolve para um DC)
    target = (request.target or "").strip() or domain
    if not target:
        raise HTTPException(
            status_code=422,
            detail="Informe o domínio ou o controlador de domínio (DC) de destino.",
        )

    try:
        if is_kerberos:
            await _asyncio.to_thread(
                _do_change_domain_password_kerberos,
                target, domain, username, request.new_password, ccache,
                (request.kdc_host or "").strip() or None,
            )
        elif is_ntlm:
            lmhash, nthash = _split_ntlm_hash(ntlm_hash)
            await _asyncio.to_thread(
                _do_change_domain_password,
                target, username, request.new_password, "", lmhash, nthash,
            )
        else:
            await _asyncio.to_thread(
                _do_change_domain_password,
                target, username, request.new_password, current_password, "", "",
            )
    except HTTPException:
        raise
    except Exception as e:
        err = str(e)
        low = err.lower()
        if "password_restriction" in low or "status_password_restriction" in low:
            raise HTTPException(status_code=400, detail={
                "error": "password_policy",
                "message": "A nova senha não atende à política de senha do domínio (tamanho, complexidade ou histórico).",
            })
        if "wrong_password" in low or "status_wrong_password" in low:
            raise HTTPException(status_code=401, detail={
                "error": "wrong_password",
                "message": "Senha atual incorreta." if not is_ntlm else "Hash NTLM atual incorreto.",
            })
        if is_kerberos and any(k in low for k in [
            "kpasswd", "kerberos", "krb_ap_err", "kdc_err", "skew", "ticket",
            "ccache", "krb5", "auth_error", "accessdenied", "access denied",
        ]):
            raise HTTPException(status_code=401, detail={
                "error": "kerberos_error",
                "message": f"Falha na troca via Kerberos (ccache). Verifique a validade do ticket, o relógio (clock skew), o KDC e as permissões: {err}",
            })
        if "no_such_user" in low or "status_no_such_user" in low:
            raise HTTPException(status_code=404, detail={
                "error": "no_such_user",
                "message": "Usuário não encontrado no domínio.",
            })
        if any(k in low for k in ["timed out", "timeout", "connection refused",
                                   "unreachable", "econnrefused", "errno 111",
                                   "errno 110", "netbios"]):
            raise HTTPException(status_code=503, detail={
                "error": "connection_error",
                "message": f"Não foi possível conectar ao alvo '{target}': {err}",
            })
        raise HTTPException(status_code=500, detail={
            "error": "change_password_failed",
            "message": f"Falha ao trocar a senha: {err}",
        })

    account_label = username or "(conta do ccache)"
    return {
        "success": True,
        "message": f"Senha alterada com sucesso para '{account_label}'.",
        "username": username or None,
        "domain": domain or None,
        "target": target,
    }


# Include router
app.include_router(api_router)

# Include V2 router (ID-based endpoints)
from routes_v2 import router as router_v2
app.include_router(router_v2)

# AD Explorer (exploração da árvore do Active Directory)
from ad_routes import router as router_ad
app.include_router(router_ad)

# Módulo GIT (busca no GitHub, clone e pipeline de indexação)
from git_routes import router as router_git
app.include_router(router_git)

# Overrides de DNS (Configurações -> DNS; aplicados no /etc/hosts)
from dns_routes import router as router_dns
app.include_router(router_dns)

# Git Instances (plataformas Git: fingerprint, whoami, listagem/clone de projetos)
from git_instances_routes import router as router_git_instances
app.include_router(router_git_instances)

# Auditoria de chamadas externas (OUTBOUND)
from audit_routes import router as router_audit
app.include_router(router_audit)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)

def vacuum_database():
    """
    Executa VACUUM no banco de dados para otimizar e recuperar espaço em disco.
    Só executa se a fragmentação for maior que 20%.
    Deve ser executado antes do backup.
    """
    import sqlite3
    from database import DATABASE_PATH

    print("=== VACUUM: Verificando fragmentação do banco de dados... ===", flush=True)

    if not DATABASE_PATH:
        print("=== VACUUM: PostgreSQL in use, skipping SQLite vacuum ===", flush=True)
        return True

    try:
        if not os.path.exists(DATABASE_PATH):
            print("=== VACUUM: Database file not found, skipping ===", flush=True)
            return False
        
        # Verificar fragmentação
        conn = sqlite3.connect(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT
                freelist_count * 100.0 / page_count AS fragmentation_percent
            FROM
                pragma_freelist_count(),
                pragma_page_count();
        """)
        result = cursor.fetchone()
        fragmentation = result[0] if result and result[0] else 0
        
        print(f"=== VACUUM: Fragmentação atual: {fragmentation:.2f}% ===", flush=True)
        
        # Só executar VACUUM se fragmentação > 20%
        if fragmentation <= 20:
            print(f"=== VACUUM: Fragmentação abaixo de 20%, VACUUM não necessário ===", flush=True)
            conn.close()
            return True
        
        print(f"=== VACUUM: Fragmentação acima de 20%, iniciando otimização... ===", flush=True)
        
        # Obter tamanho antes
        size_before = os.path.getsize(DATABASE_PATH)
        
        # Executar VACUUM
        conn.execute("VACUUM;")
        conn.close()
        
        # Obter tamanho depois
        size_after = os.path.getsize(DATABASE_PATH)
        saved = size_before - size_after
        
        if saved > 0:
            print(f"=== VACUUM: Database optimized, saved {saved} bytes ({saved/1024:.1f} KB) ===", flush=True)
        else:
            print("=== VACUUM: Database optimized ===", flush=True)
        
        return True
    except Exception as e:
        print(f"=== VACUUM ERROR: Failed to vacuum database: {e} ===", flush=True)
        return False


def backup_database():
    """
    Cria um backup comprimido do banco de dados na pasta ./backups/
    Formato: db_YYYYMMDD_EPOCH.db.gz
    """
    import gzip
    import shutil
    from database import DATABASE_PATH, DATA_DIR

    print("=== BACKUP: Iniciando backup do banco de dados... ===", flush=True)

    if not DATABASE_PATH:
        print("=== BACKUP: PostgreSQL in use, skipping SQLite backup ===", flush=True)
        return None

    try:
        # Criar diretório de backups se não existir
        backup_dir = os.path.join(DATA_DIR, "backups")
        os.makedirs(backup_dir, exist_ok=True)

        # Verificar se o banco existe
        if not os.path.exists(DATABASE_PATH):
            print("=== BACKUP: Database file not found, skipping backup ===", flush=True)
            return None
        
        # Gerar nome do arquivo de backup
        now = datetime.now()
        epoch = int(now.timestamp())
        date_str = now.strftime("%Y%m%d")
        backup_filename = f"db_{date_str}_{epoch}.db.gz"
        backup_path = os.path.join(backup_dir, backup_filename)
        
        # Criar backup comprimido
        with open(DATABASE_PATH, 'rb') as f_in:
            with gzip.open(backup_path, 'wb', compresslevel=6) as f_out:
                shutil.copyfileobj(f_in, f_out)
        
        # Obter tamanho do backup
        backup_size = os.path.getsize(backup_path)
        original_size = os.path.getsize(DATABASE_PATH)
        compression_ratio = (1 - backup_size / original_size) * 100 if original_size > 0 else 0
        
        print(f"=== BACKUP: Database backed up to {backup_filename} ({backup_size} bytes, {compression_ratio:.1f}% compression) ===", flush=True)
        return backup_path
    except Exception as e:
        print(f"=== BACKUP ERROR: Failed to backup database: {e} ===", flush=True)
        return None

@app.on_event("startup")
async def startup_event():
    print("=== STARTUP: Starting application ===", flush=True)
    
    # Otimizar banco de dados (VACUUM)
    vacuum_database()
    
    # Backup do banco de dados antes de qualquer operação
    backup_database()
    
    await init_db()
    print("=== STARTUP: Database initialized ===", flush=True)

    # Reaplica os overrides de DNS no /etc/hosts (o Docker recria o arquivo no restart)
    try:
        import dns_hosts
        from database import AsyncSessionLocal
        async with AsyncSessionLocal() as _db:
            _r = await dns_hosts.apply_hosts(_db)
        print(f"=== STARTUP: DNS overrides aplicados ({_r.get('count')}, written={_r.get('written')}) ===", flush=True)
    except Exception as _e:
        logger.warning(f"[startup] falha ao aplicar DNS overrides: {_e}")

    # Criar instâncias padrão de plugins se não existirem
    try:
        await create_default_plugin_instances()
        print("=== STARTUP: Default plugin instances checked/created ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP WARNING: Error creating default plugin instances: {e} ===", flush=True)
    
    # Inicializar serviço OCR/Tika
    try:
        from ocr_service import initialize_tika
        tika_available = await initialize_tika()
        if tika_available:
            print("=== STARTUP: Tika OCR service initialized ===", flush=True)
        else:
            print("=== STARTUP: Tika OCR service not available (will retry on demand) ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP WARNING: Tika OCR service error: {e} ===", flush=True)
    
    # Carregar findings do GitLeaks do banco de dados
    try:
        from leaks_service import get_gitleaks_service
        service = get_gitleaks_service()
        db_count = await service.load_findings_from_db()
        print(f"=== STARTUP: GitLeaks findings loaded from database: {db_count} ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP WARNING: Failed to load GitLeaks findings: {e} ===", flush=True)
    
    # Iniciar worker de downloads em background
    try:
        from download_worker import start_download_worker
        await start_download_worker()
        print("=== STARTUP: Download worker started successfully ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to start download worker: {e} ===", flush=True)
    
    # Iniciar scanner de diretórios em background
    try:
        from directory_scanner import start_directory_scanner
        await start_directory_scanner()
        print("=== STARTUP: Directory scanner started successfully ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to start directory scanner: {e} ===", flush=True)
    
    # Iniciar worker de OCR em background
    try:
        from ocr_worker import start_ocr_worker
        await start_ocr_worker()
        print("=== STARTUP: OCR worker started successfully ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to start OCR worker: {e} ===", flush=True)
    
    # Iniciar worker de share scan em background
    try:
        from share_scan_worker import start_share_scan_worker
        await start_share_scan_worker()
        print("=== STARTUP: Share scan worker started successfully ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to start share scan worker: {e} ===", flush=True)

    # Inicializar índice do OpenSearch (módulo GIT) - best effort
    try:
        import asyncio
        import opensearch_client
        if opensearch_client.is_enabled():
            ok = await asyncio.to_thread(opensearch_client.ensure_index)
            print(f"=== STARTUP: OpenSearch index ready: {ok} ===", flush=True)
        else:
            print("=== STARTUP: OpenSearch disabled (OPENSEARCH_URL not set) ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP WARNING: OpenSearch init error: {e} ===", flush=True)

    # Iniciar worker de clone Git em background
    try:
        from git_clone_worker import start_git_clone_worker
        await start_git_clone_worker()
        print("=== STARTUP: Git clone worker started successfully ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to start git clone worker: {e} ===", flush=True)

    # Iniciar worker de exclusão assíncrona (repos/servers marcados p/ exclusão)
    try:
        from deletion_worker import start_deletion_worker
        await start_deletion_worker()
        print("=== STARTUP: Deletion worker started successfully ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to start deletion worker: {e} ===", flush=True)

    # Iniciar watchdog de banco de dados
    try:
        from db_watchdog import start_db_watchdog
        await start_db_watchdog()
        print("=== STARTUP: Database watchdog started successfully ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to start DB watchdog: {e} ===", flush=True)

    # Retomar jobs do AD Explorer interrompidos por reinício do backend
    try:
        from ad_routes import recover_interrupted_ad_jobs
        await recover_interrupted_ad_jobs()
        print("=== STARTUP: AD Explorer jobs recovered ===", flush=True)
    except Exception as e:
        print(f"=== STARTUP ERROR: Failed to recover AD jobs: {e} ===", flush=True)


async def create_default_plugin_instances():
    """
    Cria instâncias padrão de plugins se não existir nenhuma instância.
    Cada plugin terá uma instância padrão sem autenticação.
    """
    from database import AsyncSessionLocal
    
    async with AsyncSessionLocal() as db:
        # Verificar se existem instâncias
        result = await db.execute(select(PluginInstance))
        existing_instances = result.scalars().all()
        
        if len(existing_instances) > 0:
            print(f"=== STARTUP: Found {len(existing_instances)} existing plugin instances ===", flush=True)
            return
        
        # Criar instância padrão para SOAP API
        soap_instance = PluginInstance(
            name="SOAP Padrão",
            plugin_type="soap_api",
            description="Instância padrão do plugin SOAP (sem URL configurada)",
            config={},  # Sem URL configurada
            is_default=True,
            is_active=True
        )
        db.add(soap_instance)
        
        # Criar instância padrão para Interação Direta
        direct_instance = PluginInstance(
            name="Interação Direta Padrão",
            plugin_type="direct_interaction",
            description="Instância padrão do plugin de Interação Direta (sem autenticação)",
            config={"credential_id": None},  # Sem credencial
            is_default=True,
            is_active=True
        )
        db.add(direct_instance)
        
        await db.commit()
        print("=== STARTUP: Created default plugin instances (SOAP and Direct Interaction) ===", flush=True)

@app.on_event("shutdown")
async def shutdown_event():
    # Parar watchdog de banco de dados
    try:
        from db_watchdog import stop_db_watchdog
        await stop_db_watchdog()
        logging.info("DB watchdog stopped")
    except Exception as e:
        logging.warning(f"Error stopping DB watchdog: {e}")
    
    # Parar worker de downloads
    from download_worker import stop_download_worker
    await stop_download_worker()
    logging.info("Download worker stopped")
    
    # Parar scanner de diretórios
    from directory_scanner import stop_directory_scanner
    await stop_directory_scanner()
    logging.info("Directory scanner stopped")

    # Parar worker de share scan
    try:
        from share_scan_worker import stop_share_scan_worker
        await stop_share_scan_worker()
        logging.info("Share scan worker stopped")
    except Exception as e:
        logging.warning(f"Error stopping share scan worker: {e}")

    # Parar worker de clone Git
    try:
        from git_clone_worker import stop_git_clone_worker
        await stop_git_clone_worker()
        logging.info("Git clone worker stopped")
    except Exception as e:
        logging.warning(f"Error stopping git clone worker: {e}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8001)