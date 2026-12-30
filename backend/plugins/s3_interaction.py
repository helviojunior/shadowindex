"""
S3 Interaction Plugin

Plugin for interacting with Amazon S3 and S3-compatible object stores
(MinIO, Wasabi, Ceph RGW, DigitalOcean Spaces, etc.).

It implements the exact same BasePlugin interface used by the SMB/Direct
Interaction plugin, so the rest of the application (crawler, share scan,
download worker, interactive browser) talks to it the same way. Only the
connection layer differs: here the "connection mode" is the S3 API via boto3.

Mapping to the generic model used across the app:
    - A "share" is an S3 bucket.
    - A "directory" is a key prefix (delimited by '/').
    - A "file" is an S3 object.
    - Paths use the same UNC-style convention as SMB
      (``\\\\server\\bucket\\prefix\\object``) so stored paths, parent/child
      relationships and path parsing stay 100% identical to the SMB plugin.

Configuration (stored on the plugin instance):
    - credential_id: ID of the credential to use (must be 'aws' type:
      aws_access_key_id / aws_secret_access_key)
    - endpoint_url: Optional custom endpoint for S3-compatible stores
      (e.g. https://minio.example.com:9000). Empty => AWS S3.
    - region: Optional region (default: us-east-1)
    - path_style: Force path-style addressing (needed by most S3-compatible
      stores). Default: False (virtual-hosted style, AWS default)
    - verify_ssl: Verify TLS certificates. Default: True
"""

import asyncio
import logging
from typing import List, Optional, Dict, Any
from datetime import datetime, timezone

from .base import (
    BasePlugin,
    PluginConfig,
    ShareInfo,
    DirectoryItem,
    FileContent,
    SqlResult,
)
from .exceptions import (
    PluginException,
    ConnectionException,
    AuthenticationFailureException,
    NotImplementedException,
    AccessDeniedException,
    ItemNotFoundException,
    CredentialNotSetException,
    ServerUnreachableException,
)
from .cache import get_cache

logger = logging.getLogger(__name__)


class S3InteractionPlugin(BasePlugin):
    """
    Plugin for Amazon S3 and S3-compatible object stores.

    Implements the same interface as the SMB plugin; only the connection mode
    (boto3 / S3 API) is different and fully transparent to the rest of the app.
    """

    PLUGIN_TYPE = "s3"
    PLUGIN_NAME = "Amazon S3 / Compatível"
    PLUGIN_VERSION = "1.0.0"
    PLUGIN_DESCRIPTION = "Interação com Amazon S3 e compatíveis (MinIO, Wasabi, etc.) via API S3"
    REQUIRED_CONFIG = ["credential_id"]

    def __init__(self, config: PluginConfig, proxy_url: Optional[str] = None):
        super().__init__(config, proxy_url)

        # Credential configuration - MUST be 'aws' type
        self.credential_id = config.get("credential_id")
        self._credential = None  # Loaded/set externally via set_credential
        self._credential_id_used = None
        self._on_auth_success_callback = None

        # Connection configuration
        self.endpoint_url = (config.get("endpoint_url") or "").strip() or None
        self.region = (config.get("region") or "").strip() or "us-east-1"
        self.path_style = bool(config.get("path_style", False))
        self.verify_ssl = bool(config.get("verify_ssl", True))

        self.cache = get_cache()

        logger.info(
            f"S3InteractionPlugin initialized: endpoint={self.endpoint_url or 'AWS'}, "
            f"region={self.region}, path_style={self.path_style}, "
            f"credential_id={self.credential_id}"
        )
        if proxy_url:
            logger.info(f"S3InteractionPlugin initialized with proxy: {proxy_url}")

    # ------------------------------------------------------------------
    # Credential / callbacks (same contract as the SMB plugin)
    # ------------------------------------------------------------------
    def set_on_auth_success_callback(self, callback):
        """Set a callback (async, takes credential_id) called on successful auth."""
        self._on_auth_success_callback = callback

    async def _notify_auth_success(self):
        if self._on_auth_success_callback and self._credential_id_used:
            try:
                await self._on_auth_success_callback(self._credential_id_used)
            except Exception as e:
                logger.warning(f"Error in auth success callback: {e}")

    def set_credential(self, credential: Dict[str, Any], credential_id: int = None):
        """
        Set the credential to use for S3 operations.

        Args:
            credential: dict with aws_access_key_id / aws_secret_access_key
            credential_id: optional credential ID for verification tracking
        """
        if credential.get("credential_type") != "aws":
            raise PluginException(
                "Credencial inválida: apenas credenciais do tipo 'aws' são suportadas para S3",
                {"credential_type": credential.get("credential_type")},
            )
        self._credential = credential
        self._credential_id_used = credential_id or credential.get("id")

    @classmethod
    def get_config_schema(cls) -> Dict[str, Any]:
        """Get JSON schema for S3 plugin configuration"""
        return {
            "type": "object",
            "properties": {
                "credential_id": {
                    "type": "integer",
                    "title": "Credencial",
                    "description": "ID da credencial (tipo aws: Access Key ID / Secret Access Key)",
                },
                "endpoint_url": {
                    "type": "string",
                    "title": "Endpoint",
                    "description": "Endpoint customizado para S3-compatível (ex.: https://minio.exemplo.com:9000). Vazio = AWS S3.",
                    "default": "",
                },
                "region": {
                    "type": "string",
                    "title": "Região",
                    "description": "Região do bucket (ex.: us-east-1)",
                    "default": "us-east-1",
                },
                "path_style": {
                    "type": "boolean",
                    "title": "Path-style addressing",
                    "description": "Forçar path-style (necessário para a maioria dos serviços compatíveis)",
                    "default": False,
                },
                "verify_ssl": {
                    "type": "boolean",
                    "title": "Verificar TLS",
                    "description": "Validar certificados TLS do endpoint",
                    "default": True,
                },
            },
            "required": ["credential_id"],
        }

    # ------------------------------------------------------------------
    # boto3 client
    # ------------------------------------------------------------------
    def _get_client(self):
        """Build a boto3 S3 client from the configured credential + settings."""
        try:
            import boto3
            from botocore.config import Config as BotoConfig
        except ImportError as e:  # pragma: no cover - boto3 is in requirements
            raise PluginException(
                "Biblioteca boto3 não instalada no backend",
                {"error": str(e)},
            )

        if not self._credential:
            raise CredentialNotSetException(
                operation="S3",
                plugin_name=self.PLUGIN_NAME,
                message="Credencial não configurada. Configure uma credencial 'aws' na instância do plugin.",
            )

        access_key = self._credential.get("aws_access_key_id")
        secret_key = self._credential.get("aws_secret_access_key")
        if not access_key or not secret_key:
            raise CredentialNotSetException(
                operation="S3",
                plugin_name=self.PLUGIN_NAME,
                message="Credencial 'aws' incompleta: Access Key ID e Secret Access Key são obrigatórios.",
            )

        config_kwargs = {
            "region_name": self.region,
            "signature_version": "s3v4",
            "retries": {"max_attempts": 3, "mode": "standard"},
        }
        if self.path_style:
            config_kwargs["s3"] = {"addressing_style": "path"}

        # Proxy support (http/https; socks requires PySocks on the host)
        if self.proxy_url:
            config_kwargs["proxies"] = {
                "http": self.proxy_url,
                "https": self.proxy_url,
            }

        boto_config = BotoConfig(**config_kwargs)

        return boto3.client(
            "s3",
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            endpoint_url=self.endpoint_url,
            region_name=self.region,
            verify=self.verify_ssl,
            config=boto_config,
        )

    @staticmethod
    def _raise_mapped(err: Exception, path: str = "", server: str = ""):
        """Map a botocore/boto3 error to the standard plugin exceptions."""
        try:
            from botocore.exceptions import ClientError, EndpointConnectionError, ConnectTimeoutError
        except ImportError:
            raise ConnectionException(server=server or path, message=str(err), original_error=err)

        if isinstance(err, (EndpointConnectionError, ConnectTimeoutError)):
            raise ServerUnreachableException(
                server=server or path,
                message=f"Endpoint S3 inacessível: {err}",
                original_error=err,
            )

        if isinstance(err, ClientError):
            code = str(err.response.get("Error", {}).get("Code", "")).lower()
            status = err.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in ("nosuchkey", "nosuchbucket", "notfound", "404") or status == 404:
                raise ItemNotFoundException(path=path or server, message=str(err))
            if code in ("accessdenied", "403", "allaccessdisabled") or status == 403:
                raise AccessDeniedException(path=path or server, message=str(err))
            if code in ("invalidaccesskeyid", "signaturedoesnotmatch", "invalidsecurity", "401") or status == 401:
                raise AuthenticationFailureException(reason=str(err))
        # Fallback
        raise ConnectionException(server=server or path, message=str(err), original_error=err)

    # ------------------------------------------------------------------
    # Path parsing (same UNC-style convention as the SMB plugin)
    # ------------------------------------------------------------------
    def _parse_s3_path(self, path: str) -> tuple:
        """
        Parse an UNC-style path into (server, bucket, key).

        Accepted formats (mirrors the SMB plugin):
            - \\\\server\\bucket\\prefix\\object
            - //server/bucket/prefix/object
            - server/bucket/prefix/object

        Returns:
            (server, bucket, key) where key uses forward slashes ('' at root).
        """
        normalized = path.replace("\\", "/").strip("/")
        parts = normalized.split("/")
        if len(parts) < 2:
            raise PluginException(f"Caminho inválido: {path}. Use o formato: server/bucket/prefix")
        server = parts[0]
        bucket = parts[1]
        key = "/".join(parts[2:]) if len(parts) > 2 else ""
        return server, bucket, key

    # ------------------------------------------------------------------
    # Interface methods
    # ------------------------------------------------------------------
    async def health_check(self) -> Dict[str, Any]:
        """Check connectivity by listing buckets."""
        loop = asyncio.get_event_loop()

        def do_check():
            client = self._get_client()
            resp = client.list_buckets()
            return [b["Name"] for b in resp.get("Buckets", [])]

        try:
            buckets = await loop.run_in_executor(None, do_check)
            return {
                "healthy": True,
                "message": f"Conexão S3 OK ({len(buckets)} bucket(s) acessível(is))",
                "details": {
                    "endpoint": self.endpoint_url or "AWS S3",
                    "region": self.region,
                    "path_style": self.path_style,
                    "credential_configured": self._credential is not None,
                },
            }
        except Exception as e:
            return {
                "healthy": False,
                "message": f"Falha na conexão S3: {str(e)}",
                "details": {
                    "endpoint": self.endpoint_url or "AWS S3",
                    "region": self.region,
                    "error": str(e),
                },
            }

    async def resolve_address(self, hostname: str, ignore_cache: bool = False) -> str:
        """
        S3 connects to a configured endpoint, not to a resolved host, so there
        is nothing to resolve. Returns the input unchanged (kept as a label).
        """
        return hostname

    async def list_shares(self, server_ip: str, ignore_cache: bool = False) -> List[ShareInfo]:
        """List S3 buckets (buckets are modeled as shares)."""
        cache_params = {"server_ip": server_ip, "credential_id": self.credential_id,
                        "endpoint": self.endpoint_url}

        if not ignore_cache:
            cached = await self.cache.get("s3_shares", cache_params)
            if cached:
                logger.debug(f"S3 buckets cache hit for {server_ip}")
                return [ShareInfo(**s) for s in cached]

        loop = asyncio.get_event_loop()

        def do_list_buckets():
            client = self._get_client()
            resp = client.list_buckets()
            result = []
            for b in resp.get("Buckets", []):
                name = b.get("Name")
                if not name:
                    continue
                created = b.get("CreationDate")
                remark = created.isoformat() if hasattr(created, "isoformat") else ""
                result.append(ShareInfo(name=name, share_type="disk", remark=remark))
            return result

        try:
            shares = await loop.run_in_executor(None, do_list_buckets)
            await self.cache.set("s3_shares", cache_params, [s.__dict__ for s in shares], ttl_hours=24)
            await self._notify_auth_success()
            logger.info(f"Listed {len(shares)} S3 bucket(s) for {server_ip}")
            return shares
        except (AuthenticationFailureException, ConnectionException, ServerUnreachableException, AccessDeniedException):
            raise
        except Exception as e:
            logger.error(f"Failed to list S3 buckets for {server_ip}: {e}")
            self._raise_mapped(e, server=server_ip)

    async def list_directory(self, path: str, ignore_cache: bool = False) -> List[DirectoryItem]:
        """List objects/prefixes under a bucket prefix (one level, delimited)."""
        server_ip, bucket, key = self._parse_s3_path(path)
        # S3 prefix (forward slashes, trailing slash unless root)
        prefix = key.replace("\\", "/")
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        # UNC-style base for building child full paths
        rel_bs = key.replace("/", "\\")

        cache_params = {
            "server_ip": server_ip,
            "bucket": bucket,
            "prefix": prefix,
            "credential_id": self.credential_id,
            "endpoint": self.endpoint_url,
        }

        if not ignore_cache:
            cached = await self.cache.get("s3_dir", cache_params)
            if cached:
                logger.debug(f"S3 directory cache hit for {path}")
                return [DirectoryItem(**d) for d in cached]

        loop = asyncio.get_event_loop()

        def build_full_path(name: str) -> str:
            if rel_bs:
                return f"\\\\{server_ip}\\{bucket}\\{rel_bs}\\{name}"
            return f"\\\\{server_ip}\\{bucket}\\{name}"

        def do_list_directory():
            client = self._get_client()
            paginator = client.get_paginator("list_objects_v2")
            page_kwargs = {"Bucket": bucket, "Delimiter": "/"}
            if prefix:
                page_kwargs["Prefix"] = prefix

            items = []
            seen_dirs = set()
            for page in paginator.paginate(**page_kwargs):
                # Folders (common prefixes)
                for cp in page.get("CommonPrefixes", []) or []:
                    cp_key = cp.get("Prefix", "")
                    name = cp_key[len(prefix):].rstrip("/") if prefix else cp_key.rstrip("/")
                    if not name or name in seen_dirs:
                        continue
                    seen_dirs.add(name)
                    items.append(DirectoryItem(
                        name=name,
                        item_type="Directory",
                        full_path=build_full_path(name),
                        size=0,
                    ))
                # Objects (files)
                for obj in page.get("Contents", []) or []:
                    obj_key = obj.get("Key", "")
                    # Skip the folder placeholder object (key == prefix)
                    if prefix and obj_key == prefix:
                        continue
                    name = obj_key[len(prefix):] if prefix else obj_key
                    # Skip anything nested (shouldn't happen with Delimiter) or empty
                    if not name or "/" in name:
                        continue
                    modified_at = obj.get("LastModified")
                    if modified_at is not None and modified_at.tzinfo is not None:
                        try:
                            modified_at = modified_at.astimezone(timezone.utc).replace(tzinfo=None)
                        except Exception:
                            pass
                    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
                    items.append(DirectoryItem(
                        name=name,
                        item_type="File",
                        full_path=build_full_path(name),
                        size=obj.get("Size", 0) or 0,
                        modified_at=modified_at,
                        extension=extension,
                    ))
            return items

        try:
            items = await loop.run_in_executor(None, do_list_directory)
            await self.cache.set("s3_dir", cache_params, [d.__dict__ for d in items], ttl_hours=24)
            await self._notify_auth_success()
            logger.info(f"Listed {len(items)} item(s) in {path}")
            return items
        except (AuthenticationFailureException, ConnectionException, AccessDeniedException,
                ItemNotFoundException, ServerUnreachableException):
            raise
        except Exception as e:
            logger.error(f"Failed to list S3 directory {path}: {e}")
            self._raise_mapped(e, path=path, server=server_ip)

    async def download_file(
        self,
        path: str,
        offset: int = 0,
        length: Optional[int] = None,
        ignore_cache: bool = False,
        expected_size: Optional[int] = None,
    ) -> FileContent:
        """Download an S3 object, optionally a byte range."""
        server_ip, bucket, key = self._parse_s3_path(path)
        s3_key = key.replace("\\", "/")
        if not s3_key:
            raise PluginException(f"Caminho de arquivo inválido: {path}")

        loop = asyncio.get_event_loop()

        def do_download():
            client = self._get_client()
            get_kwargs = {"Bucket": bucket, "Key": s3_key}
            # Build HTTP Range header when a partial read was requested
            if offset or (length is not None):
                if length is not None:
                    end = offset + length - 1
                    get_kwargs["Range"] = f"bytes={offset}-{end}"
                else:
                    get_kwargs["Range"] = f"bytes={offset}-"

            resp = client.get_object(**get_kwargs)
            data = resp["Body"].read()

            # Determine total size of the full object
            total_size = None
            content_range = resp.get("ContentRange")
            if content_range and "/" in content_range:
                try:
                    total_size = int(content_range.rsplit("/", 1)[-1])
                except (ValueError, IndexError):
                    total_size = None
            if total_size is None:
                cl = resp.get("ContentLength")
                total_size = (offset + cl) if (cl is not None) else len(data)

            is_complete = (offset + len(data)) >= total_size if total_size else True

            return FileContent(
                data=data,
                size=len(data),
                total_size=total_size,
                offset=offset,
                is_complete=is_complete,
            )

        try:
            content = await loop.run_in_executor(None, do_download)
            await self._notify_auth_success()
            logger.info(f"Downloaded {len(content.data)} bytes from {path}")
            return content
        except (AuthenticationFailureException, ConnectionException, AccessDeniedException,
                ItemNotFoundException, ServerUnreachableException):
            raise
        except Exception as e:
            logger.error(f"Failed to download S3 object {path}: {e}")
            self._raise_mapped(e, path=path, server=server_ip)

    async def sql_request(
        self,
        connection_string: str,
        query: str,
        timeout: int = 30,
        ignore_cache: bool = False,
        db_type: Optional[str] = None,
    ) -> SqlResult:
        """Not supported by the S3 plugin."""
        raise NotImplementedException(method="sql_request", plugin_name=self.PLUGIN_NAME)
