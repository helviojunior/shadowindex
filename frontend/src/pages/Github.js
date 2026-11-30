import { useState, useEffect, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import axios from 'axios';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Card, CardHeader, CardTitle, CardContent } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Badge } from '@/components/ui/badge';
import {
  Select, SelectTrigger, SelectValue, SelectContent, SelectItem,
} from '@/components/ui/select';
import {
  Table, TableHeader, TableBody, TableHead, TableRow, TableCell,
} from '@/components/ui/table';
import {
  Library, Search, Star, AlertTriangle, FileText,
  Loader2, Clock, CheckCircle, XCircle, RefreshCw, ExternalLink,
  GitBranch, GitCommit, DownloadCloud, MinusCircle, KeyRound, Workflow, Cpu, HardDrive,
  ArrowUp, ArrowDown, ArrowUpDown, Trash2,
} from 'lucide-react';
import {
  AlertDialog, AlertDialogContent, AlertDialogHeader, AlertDialogTitle,
  AlertDialogDescription, AlertDialogFooter, AlertDialogCancel, AlertDialogAction,
} from '@/components/ui/alert-dialog';
import OriginLogo from '@/components/OriginLogo';
import { cn } from '@/lib/utils';

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

// Tamanho legível a partir de bytes (ex.: 1.2 MB). null/0 -> '—'.
const formatBytes = (n) => {
  if (n == null || n === 0) return '—';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  let v = n, i = 0;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i += 1; }
  return `${v < 10 && i > 0 ? v.toFixed(1) : Math.round(v)} ${u[i]}`;
};

const STATUS_META = {
  pending: { icon: Clock, className: 'bg-yellow-500/20 text-yellow-500 border-yellow-500/50' },
  cloning: { icon: Loader2, className: 'bg-blue-500/20 text-blue-500 border-blue-500/50', spin: true },
  cloned: { icon: CheckCircle, className: 'bg-green-500/20 text-green-500 border-green-500/50' },
  failed: { icon: XCircle, className: 'bg-red-500/20 text-red-500 border-red-500/50' },
  not_cloned: { icon: MinusCircle, className: 'bg-muted/40 text-muted-foreground border-border' },
};

// Cor de cada estado das 4 flags (pending|running|done|failed|skipped).
const FLAG_STATE_CLASS = {
  pending: 'text-muted-foreground border-border bg-muted/30',
  running: 'text-blue-500 border-blue-500/50 bg-blue-500/20',
  done: 'text-green-500 border-green-500/50 bg-green-500/20',
  failed: 'text-red-500 border-red-500/50 bg-red-500/20',
  skipped: 'text-muted-foreground border-border bg-muted/20 opacity-60',
};

// As 4 dimensões (flags) de cada repositório e o ícone de cada uma.
const FLAG_DIMS = [
  { key: 'downloaded', field: 'downloaded_state', icon: DownloadCloud },
  { key: 'processed', field: 'processed_state', icon: Cpu },
  { key: 'secrets', field: 'secrets_state', icon: KeyRound },
  { key: 'pipelines', field: 'pipelines_state', icon: Workflow },
];

// Cards de estatística no mesmo padrão das outras telas (borda colorida à esquerda).
const STAT_STYLES = {
  total:   { icon: GitBranch,     text: 'text-blue-500',   border: 'border-l-blue-500' },
  pending: { icon: Clock,         text: 'text-yellow-500', border: 'border-l-yellow-500' },
  cloning: { icon: Loader2,       text: 'text-blue-500',   border: 'border-l-blue-500', spin: true },
  cloned:  { icon: DownloadCloud, text: 'text-cyan-500',   border: 'border-l-cyan-500' },
  failed:  { icon: XCircle,       text: 'text-red-500',    border: 'border-l-red-500' },
};

export default function Github() {
  const { t } = useTranslation('github');
  const navigate = useNavigate();

  const [repos, setRepos] = useState([]);
  const [total, setTotal] = useState(0);
  const [loading, setLoading] = useState(false);
  const [q, setQ] = useState('');
  const [statusFilter, setStatusFilter] = useState('all');
  const [sort, setSort] = useState('updated'); // coluna de ordenação
  const [order, setOrder] = useState('desc');   // 'asc' | 'desc'
  const [stats, setStats] = useState(null);

  const [contentQ, setContentQ] = useState('');
  const [contentHits, setContentHits] = useState(null);
  const [contentBackend, setContentBackend] = useState('');
  const [searchingContent, setSearchingContent] = useState(false);
  const [retryBusy, setRetryBusy] = useState(null); // guid em retry, ou 'all'
  const [flagBusy, setFlagBusy] = useState(null); // `${guid}:${dim}` em reexecução
  const [deleteTarget, setDeleteTarget] = useState(null); // repo em exclusão (modal)
  const [deleteConfirm, setDeleteConfirm] = useState(''); // texto digitado p/ confirmar
  const [deleteBusy, setDeleteBusy] = useState(false);

  const loadRepos = useCallback(async () => {
    setLoading(true);
    try {
      const params = new URLSearchParams();
      if (q) params.set('q', q);
      if (statusFilter !== 'all') params.set('clone_status', statusFilter);
      params.set('sort', sort);
      params.set('order', order);
      params.set('limit', '100');
      const res = await axios.get(`${API}/git/repos?${params.toString()}`);
      setRepos(res.data?.repos || []);
      setTotal(res.data?.total || 0);
    } catch (e) {
      console.error(e);
      toast.error(t('toast.loadError'));
    } finally {
      setLoading(false);
    }
  }, [q, statusFilter, sort, order, t]);

  // Clique no cabeçalho: alterna asc/desc na mesma coluna, ou troca de coluna
  // (nova coluna de texto começa asc; numérica começa desc).
  const toggleSort = useCallback((col) => {
    if (sort === col) {
      setOrder((o) => (o === 'asc' ? 'desc' : 'asc'));
    } else {
      setSort(col);
      setOrder((col === 'language' || col === 'name') ? 'asc' : 'desc');
    }
  }, [sort]);

  // Cabeçalho de coluna ordenável (clicável, com seta de direção).
  const sortHead = (col, label, align = 'left') => {
    const active = sort === col;
    const Icon = active ? (order === 'asc' ? ArrowUp : ArrowDown) : ArrowUpDown;
    return (
      <TableHead className={cn(align === 'right' && 'text-right')}>
        <button
          type="button"
          onClick={() => toggleSort(col)}
          className={cn(
            'inline-flex items-center gap-1 select-none transition-colors hover:text-foreground',
            align === 'right' && 'flex-row-reverse',
            active ? 'text-foreground font-medium' : 'text-muted-foreground',
          )}
        >
          <span>{label}</span>
          <Icon className={cn('h-3.5 w-3.5', !active && 'opacity-40')} />
        </button>
      </TableHead>
    );
  };

  const loadStats = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/git/repos/stats`);
      setStats(res.data);
    } catch (e) { /* noop */ }
  }, []);

  useEffect(() => { loadRepos(); loadStats(); }, [loadRepos, loadStats]);

  // Exclusão assíncrona: marca o repo para o deletion_worker (índice -> disco -> DB).
  const confirmDelete = async () => {
    if (!deleteTarget) return;
    if (deleteConfirm.trim() !== deleteTarget.full_name) return;
    setDeleteBusy(true);
    try {
      await axios.post(`${API}/git/repos/${deleteTarget.guid}/request-delete`, {
        confirm_name: deleteConfirm.trim(),
      });
      toast.success(t('delete.queued'));
      setDeleteTarget(null);
      setDeleteConfirm('');
      await Promise.all([loadRepos(), loadStats()]);
    } catch (e) {
      toast.error(e?.response?.data?.detail || t('delete.error'));
    } finally {
      setDeleteBusy(false);
    }
  };

  // Favorito: marca/desmarca e recarrega (favoritos vêm primeiro — ordenação no backend).
  const toggleFavorite = async (repo) => {
    const next = !repo.favorite;
    // otimista: reflete já na lista
    setRepos(rs => rs.map(x => x.guid === repo.guid ? { ...x, favorite: next } : x));
    try {
      await axios.post(`${API}/git/repos/${repo.guid}/favorite`, { favorite: next });
      loadRepos();
    } catch (e) {
      setRepos(rs => rs.map(x => x.guid === repo.guid ? { ...x, favorite: repo.favorite } : x));
      toast.error(t('favorite.error'));
    }
  };

  const runContentSearch = async () => {
    const term = contentQ.trim();
    if (!term) return;
    setSearchingContent(true);
    try {
      const res = await axios.get(`${API}/git/search/content?q=${encodeURIComponent(term)}&limit=50`);
      setContentHits(res.data?.hits || []);
      setContentBackend(res.data?.backend || '');
    } catch (e) {
      console.error(e);
      toast.error(t('toast.searchError'));
    } finally {
      setSearchingContent(false);
    }
  };

  // Abre o resultado da busca de conteúdo em NOVA ABA, já com o arquivo aberto no
  // commit correto (mesmo deep-link usado pela tela de Leaks).
  const openContentHit = (h) => {
    const params = new URLSearchParams();
    if (h.rel_path) params.set('file', h.rel_path);
    if (h.commit_hash) params.set('commit', h.commit_hash);
    const qs = params.toString();
    window.open(`/git/${h.repo_guid}${qs ? `?${qs}` : ''}`, '_blank', 'noopener');
  };

  // Tenta clonar novamente um repositório com falha (preserva modo/proxy no backend).
  const retryRepo = async (guid) => {
    setRetryBusy(guid);
    try {
      await axios.post(`${API}/git/repos/${guid}/retry`);
      toast.success(t('toast.retryQueued'));
      await Promise.all([loadRepos(), loadStats()]);
    } catch (e) {
      console.error(e);
      toast.error(t('toast.retryError'));
    } finally {
      setRetryBusy(null);
    }
  };

  // Reenfileira o clone de TODOS os repositórios com falha.
  const retryFailed = async () => {
    setRetryBusy('all');
    try {
      const res = await axios.post(`${API}/git/repos/retry-failed`);
      toast.success(t('toast.retryFailedQueued', { count: res.data?.retried ?? 0 }));
      await Promise.all([loadRepos(), loadStats()]);
    } catch (e) {
      console.error(e);
      toast.error(t('toast.retryError'));
    } finally {
      setRetryBusy(null);
    }
  };

  const StatusBadge = ({ status }) => {
    const meta = STATUS_META[status] || STATUS_META.pending;
    const Icon = meta.icon;
    return (
      <Badge variant="outline" className={cn('gap-1', meta.className)}>
        <Icon className={cn('w-3 h-3', meta.spin && 'animate-spin')} />
        {t(`cloneStatus.${status}`, { defaultValue: status })}
      </Badge>
    );
  };

  // "Executar novamente" por dimensão (uma das 4 flags), individual por repo.
  const runFlag = async (guid, dim) => {
    const key = `${guid}:${dim}`;
    setFlagBusy(key);
    try {
      if (dim === 'downloaded') {
        await axios.post(`${API}/git/repos/${guid}/retry`);
      } else if (dim === 'processed') {
        await axios.post(`${API}/git/repos/${guid}/reindex`);
      } else {
        await axios.post(`${API}/git/repos/${guid}/collect`, { task: dim });
      }
      toast.success(t('toast.reRunQueued'));
      await Promise.all([loadRepos(), loadStats()]);
    } catch (e) {
      console.error(e);
      toast.error(e?.response?.data?.detail || t('toast.reRunError'));
    } finally {
      setFlagBusy(null);
    }
  };

  // Badge clicável de uma flag: mostra o estado por cor e reexecuta a dimensão.
  const FlagBadge = ({ repo, dim }) => {
    const state = repo[dim.field] || 'pending';
    const busy = flagBusy === `${repo.guid}:${dim.key}`;
    const running = busy || state === 'running';
    const Icon = running ? Loader2 : dim.icon;
    return (
      <button
        type="button"
        disabled={busy}
        onClick={(e) => { e.stopPropagation(); runFlag(repo.guid, dim.key); }}
        title={`${t(`flags.${dim.key}`)}: ${t(`flagState.${state}`, { defaultValue: state })} — ${t('table.reRun')}`}
        className={cn(
          'inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] transition-colors hover:brightness-110',
          FLAG_STATE_CLASS[state] || FLAG_STATE_CLASS.pending,
        )}
        data-testid={`git-flag-${dim.key}`}
      >
        <Icon className={cn('w-3 h-3', running && 'animate-spin')} />
        <span className="hidden xl:inline">{t(`flags.${dim.key}`)}</span>
      </button>
    );
  };

  return (
    <div className="space-y-6">
      <div className="flex items-center gap-3">
        <Library className="w-7 h-7" />
        <div>
          <h1 className="text-2xl font-bold">{t('title')}</h1>
          <p className="text-muted-foreground text-sm">{t('subtitle')}</p>
        </div>
      </div>

      {stats && (
        <div className="grid grid-cols-2 md:grid-cols-5 gap-3">
          {['total', 'pending', 'cloning', 'cloned', 'failed'].map(k => {
            const cfg = STAT_STYLES[k];
            const Icon = cfg.icon;
            const count = stats[k] ?? 0;
            return (
              <Card key={k} className={cn('border-l-4 border border-transparent', cfg.border)}>
                <CardContent className="pt-4 pb-3">
                  <div className="flex items-center justify-between">
                    <div>
                      <p className="text-2xl font-bold">{count}</p>
                      <p className={cn('text-xs uppercase', cfg.text)}>{t(`stats.${k}`)}</p>
                    </div>
                    <Icon className={cn('w-6 h-6 opacity-60', cfg.text, cfg.spin && count > 0 && 'animate-spin')} />
                  </div>
                </CardContent>
              </Card>
            );
          })}
        </div>
      )}

      {/* Content search */}
      <Card>
        <CardHeader><CardTitle className="text-lg">{t('search.contentTitle')}</CardTitle></CardHeader>
        <CardContent className="space-y-3">
          <div className="flex gap-2">
            <Input
              value={contentQ}
              onChange={(e) => setContentQ(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') runContentSearch(); }}
              placeholder={t('search.contentPlaceholder')}
              data-testid="git-content-search"
            />
            <Button onClick={runContentSearch} disabled={searchingContent}>
              {searchingContent ? <Loader2 className="w-4 h-4 animate-spin" /> : <Search className="w-4 h-4" />}
            </Button>
          </div>
          {contentHits !== null && (
            <div className="space-y-2">
              {contentBackend && <div className="text-xs text-muted-foreground">{t('search.backend')}: {contentBackend}</div>}
              {contentHits.length === 0 ? (
                <p className="text-sm text-muted-foreground">{t('search.contentEmpty')}</p>
              ) : contentHits.map((h, i) => (
                <div key={i} className="border rounded-md p-3 text-sm cursor-pointer hover:bg-muted/50"
                     onClick={() => openContentHit(h)}>
                  <div className="font-medium flex items-center gap-2">
                    <span className="text-blue-500">{h.repo_full_name}</span>
                    <span className="text-muted-foreground font-mono text-xs">{h.rel_path}</span>
                    <ExternalLink className="w-3 h-3 text-muted-foreground flex-shrink-0" />
                  </div>
                  {(h.highlights || []).map((hl, j) => (
                    <div key={j} className="text-xs font-mono text-muted-foreground mt-1"
                         dangerouslySetInnerHTML={{ __html: hl }} />
                  ))}
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Repo list */}
      <Card>
        <CardHeader className="flex flex-col md:flex-row md:items-center gap-3 md:justify-between">
          <CardTitle className="text-lg">{t('table.repo')} · {total}</CardTitle>
          <div className="flex gap-2">
            <Input
              value={q}
              onChange={(e) => setQ(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter') loadRepos(); }}
              placeholder={t('search.placeholder')}
              className="w-64"
              data-testid="git-repo-search"
            />
            <Select value={statusFilter} onValueChange={setStatusFilter}>
              <SelectTrigger className="w-40"><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t('filters.allStatus')}</SelectItem>
                <SelectItem value="pending">{t('cloneStatus.pending')}</SelectItem>
                <SelectItem value="cloning">{t('cloneStatus.cloning')}</SelectItem>
                <SelectItem value="cloned">{t('cloneStatus.cloned')}</SelectItem>
                <SelectItem value="not_cloned">{t('cloneStatus.not_cloned')}</SelectItem>
                <SelectItem value="failed">{t('cloneStatus.failed')}</SelectItem>
              </SelectContent>
            </Select>
            {(stats?.failed > 0) && (
              <Button variant="outline" className="text-amber-500 hover:text-amber-400"
                onClick={retryFailed} disabled={retryBusy === 'all'}
                data-testid="git-retry-failed">
                <RefreshCw className={cn('w-4 h-4 mr-2', retryBusy === 'all' && 'animate-spin')} />
                {t('table.retryFailed')}
              </Button>
            )}
            <Button variant="outline" size="icon" onClick={() => { loadRepos(); loadStats(); }}>
              <RefreshCw className={cn('w-4 h-4', loading && 'animate-spin')} />
            </Button>
          </div>
        </CardHeader>
        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                {sortHead('name', t('table.repo'))}
                {sortHead('language', t('table.language'))}
                {sortHead('branches', t('table.branches'), 'right')}
                {sortHead('commits', t('table.commits'), 'right')}
                {sortHead('stars', t('table.stars'), 'right')}
                {sortHead('files', t('table.files'), 'right')}
                {sortHead('size', t('table.size'), 'right')}
                {sortHead('secrets', t('table.secrets'), 'right')}
                {sortHead('pipelines', t('table.pipelines'), 'right')}
                {sortHead('leaks', t('table.leaks'), 'right')}
                {sortHead('states', t('table.states'))}
                <TableHead>{t('table.status')}</TableHead>
                <TableHead className="text-right pr-4"></TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {repos.length === 0 ? (
                <TableRow><TableCell colSpan={13} className="text-center text-muted-foreground py-8">{t('table.empty')}</TableCell></TableRow>
              ) : repos.map(r => (
                <TableRow key={r.guid} className="cursor-pointer" data-testid="git-repo-row"
                          onClick={() => navigate(`/git/${r.guid}`)}>
                  <TableCell>
                    <div className="font-medium flex items-center gap-2">
                      <button type="button"
                        className="flex-shrink-0 text-muted-foreground hover:text-amber-400 transition-colors"
                        title={t(r.favorite ? 'favorite.remove' : 'favorite.add')}
                        onClick={(e) => { e.stopPropagation(); toggleFavorite(r); }}
                        data-testid="git-fav-repo">
                        <Star className={cn('w-4 h-4', r.favorite && 'fill-amber-400 text-amber-400')} />
                      </button>
                      <OriginLogo repo={r} className="w-4 h-4 flex-shrink-0" />
                      <span>{r.full_name}</span>
                    </div>
                    {r.description && <div className="text-xs text-muted-foreground line-clamp-1 max-w-md ml-6">{r.description}</div>}
                    {(r.topics || []).length > 0 && (
                      <div className="flex flex-wrap gap-1 mt-1">
                        {(r.topics || []).slice(0, 5).map(tp => (
                          <Badge key={tp} variant="secondary" className="text-[10px]">{tp}</Badge>
                        ))}
                      </div>
                    )}
                  </TableCell>
                  <TableCell>{r.language && <Badge variant="outline">{r.language}</Badge>}</TableCell>
                  <TableCell className="text-right">
                    <span className="inline-flex items-center gap-1 text-muted-foreground"><GitBranch className="w-3 h-3" />{r.branches_count ?? '—'}</span>
                  </TableCell>
                  <TableCell className="text-right">
                    <span className="inline-flex items-center gap-1 text-muted-foreground"><GitCommit className="w-3 h-3" />{r.commits_count ?? '—'}</span>
                  </TableCell>
                  <TableCell className="text-right">
                    <span className="inline-flex items-center gap-1"><Star className="w-3 h-3" />{r.stars ?? 0}</span>
                  </TableCell>
                  <TableCell className="text-right">
                    <span className="inline-flex items-center gap-1"><FileText className="w-3 h-3" />{r.files_count ?? 0}</span>
                  </TableCell>
                  <TableCell className="text-right">
                    {r.clone_size_bytes
                      ? <span className="inline-flex items-center gap-1 text-muted-foreground"><HardDrive className="w-3 h-3" />{formatBytes(r.clone_size_bytes)}</span>
                      : <span className="text-muted-foreground">—</span>}
                  </TableCell>
                  <TableCell className="text-right">
                    {r.secrets_count > 0
                      ? <span className="inline-flex items-center gap-1 text-amber-500"><KeyRound className="w-3 h-3" />{r.secrets_count}</span>
                      : <span className="text-muted-foreground">0</span>}
                  </TableCell>
                  <TableCell className="text-right">
                    {r.pipelines_count > 0
                      ? <span className="inline-flex items-center gap-1 text-indigo-400"><Workflow className="w-3 h-3" />{r.pipelines_count}</span>
                      : <span className="text-muted-foreground">0</span>}
                  </TableCell>
                  <TableCell className="text-right">
                    {r.leaks_count > 0
                      ? <span className="inline-flex items-center gap-1 text-red-500"><AlertTriangle className="w-3 h-3" />{r.leaks_count}</span>
                      : <span className="text-muted-foreground">0</span>}
                  </TableCell>
                  <TableCell onClick={(e) => e.stopPropagation()}>
                    <div className="flex flex-wrap gap-1">
                      {FLAG_DIMS.map(dim => <FlagBadge key={dim.key} repo={r} dim={dim} />)}
                    </div>
                  </TableCell>
                  <TableCell><StatusBadge status={r.clone_status} /></TableCell>
                  <TableCell className="pr-4" onClick={(e) => e.stopPropagation()}>
                    <div className="flex items-center justify-end gap-1 whitespace-nowrap">
                      {r.clone_status === 'failed' && (
                        <Button variant="ghost" size="sm" className="h-7 text-amber-500 hover:text-amber-400"
                          title={t('table.retry')}
                          disabled={retryBusy === r.guid}
                          onClick={() => retryRepo(r.guid)}
                          data-testid="git-retry-repo">
                          <RefreshCw className={cn('w-3.5 h-3.5 mr-1', retryBusy === r.guid && 'animate-spin')} />{t('table.retry')}
                        </Button>
                      )}
                      {r.leaks_count > 0 && (
                        <Button variant="ghost" size="sm" className="h-7 text-red-500 hover:text-red-400"
                          title={t('table.viewLeaks')}
                          onClick={() => navigate(`/leaks?repo_guid=${r.guid}&repo=${encodeURIComponent(r.full_name)}`)}
                          data-testid="git-view-leaks">
                          <AlertTriangle className="w-3.5 h-3.5 mr-1" />{t('table.viewLeaks')}
                        </Button>
                      )}
                      {r.html_url && (
                        <a href={r.html_url} target="_blank" rel="noreferrer" className="text-muted-foreground hover:text-foreground">
                          <ExternalLink className="w-4 h-4" />
                        </a>
                      )}
                      {r.deletion_state ? (
                        <Badge variant="outline" className={cn(
                          'text-[10px] gap-1',
                          r.deletion_state === 'failed'
                            ? 'text-red-500 border-red-500/50'
                            : 'text-muted-foreground',
                        )}>
                          {r.deletion_state !== 'failed' && <Loader2 className="w-3 h-3 animate-spin" />}
                          {t(`delete.state.${r.deletion_state}`)}
                        </Badge>
                      ) : (
                        <Button variant="ghost" size="sm"
                          className="h-7 w-7 p-0 text-muted-foreground hover:text-red-500"
                          title={t('delete.action')}
                          onClick={() => { setDeleteTarget(r); setDeleteConfirm(''); }}
                          data-testid="git-delete-repo">
                          <Trash2 className="w-4 h-4" />
                        </Button>
                      )}
                    </div>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>

      <AlertDialog open={!!deleteTarget} onOpenChange={(o) => { if (!o) { setDeleteTarget(null); setDeleteConfirm(''); } }}>
        <AlertDialogContent onClick={(e) => e.stopPropagation()}>
          <AlertDialogHeader>
            <AlertDialogTitle className="flex items-center gap-2 text-red-500">
              <Trash2 className="w-5 h-5" />{t('delete.title')}
            </AlertDialogTitle>
            <AlertDialogDescription asChild>
              <div className="space-y-3 text-sm">
                <p>{t('delete.warning')}</p>
                <ul className="list-disc pl-5 text-muted-foreground space-y-0.5">
                  <li>{t('delete.bulletIndex')}</li>
                  <li>{t('delete.bulletDisk')}</li>
                  <li>{t('delete.bulletDb')}</li>
                </ul>
                <p className="text-muted-foreground">{t('delete.async')}</p>
                <p>{t('delete.typeToConfirm')} <code className="px-1 py-0.5 rounded bg-muted font-mono text-foreground">{deleteTarget?.full_name}</code></p>
                <Input autoFocus value={deleteConfirm}
                  className="text-foreground placeholder:text-muted-foreground"
                  onChange={(e) => setDeleteConfirm(e.target.value)}
                  placeholder={deleteTarget?.full_name}
                  onKeyDown={(e) => { if (e.key === 'Enter' && deleteConfirm.trim() === deleteTarget?.full_name) confirmDelete(); }} />
              </div>
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleteBusy}>{t('delete.cancel')}</AlertDialogCancel>
            <AlertDialogAction
              className="bg-red-600 hover:bg-red-700 focus:ring-red-600"
              disabled={deleteBusy || deleteConfirm.trim() !== deleteTarget?.full_name}
              onClick={(e) => { e.preventDefault(); confirmDelete(); }}>
              {deleteBusy ? <Loader2 className="w-4 h-4 mr-1 animate-spin" /> : <Trash2 className="w-4 h-4 mr-1" />}
              {t('delete.confirm')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </div>
  );
}
