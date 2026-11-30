import { useState, useEffect, useRef, useCallback } from 'react';
import axios from 'axios';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { Card, CardContent } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import {
  Table, TableHeader, TableBody, TableHead, TableRow, TableCell,
} from '@/components/ui/table';
import {
  Tooltip, TooltipContent, TooltipProvider, TooltipTrigger,
} from '@/components/ui/tooltip';
import {
  GitBranch, Clock, Loader2, CheckCircle, XCircle, StopCircle,
  X, RotateCcw, ChevronUp, RefreshCw, AlertTriangle, DownloadCloud, Cpu, PlayCircle, Filter,
} from 'lucide-react';
import { cn } from '@/lib/utils';
import { dateLocale } from '@/lib/datetime';

const API = `${process.env.REACT_APP_BACKEND_URL}/api`;

// Estilo dos cards de estatística (mesmo padrão da tela /downloads):
// borda esquerda colorida, número grande, label em maiúsculo colorido e ícone.
const STAT_STYLES = {
  total:      { icon: GitBranch,     text: 'text-blue-500',   border: 'border-l-blue-500',   ring: 'ring-blue-500' },
  pending:    { icon: Clock,         text: 'text-yellow-500', border: 'border-l-yellow-500', ring: 'ring-yellow-500' },
  cloning:    { icon: Loader2,       text: 'text-blue-500',   border: 'border-l-blue-500',   ring: 'ring-blue-500', spin: true },
  cloned:     { icon: DownloadCloud, text: 'text-cyan-500',   border: 'border-l-cyan-500',   ring: 'ring-cyan-500' },
  processing: { icon: Cpu,           text: 'text-purple-500', border: 'border-l-purple-500', ring: 'ring-purple-500', spin: true },
  completed:  { icon: CheckCircle,   text: 'text-green-500',  border: 'border-l-green-500',  ring: 'ring-green-500' },
  failed:     { icon: XCircle,       text: 'text-red-500',    border: 'border-l-red-500',    ring: 'ring-red-500' },
  cancelled:  { icon: X,             text: 'text-gray-500',   border: 'border-l-gray-500',   ring: 'ring-gray-500' },
};

// Cada card filtra por um conjunto de status. "cloned" (Baixado) agrega tudo que
// terminou o download (igual ao número do card), por isso lista vários status.
const FILTER_STATUSES = {
  pending: ['pending'],
  cloning: ['cloning'],
  cloned: ['cloned', 'processing', 'completed'],
  processing: ['processing'],
  completed: ['completed'],
  failed: ['failed'],
  cancelled: ['cancelled'],
};

// Status que compõem cada fila (carregados do backend por aba).
//  - Download: aguardando clone (pending) + clonando (cloning).
//  - Processamento: clonados aguardando o gate (cloned) + processando (processing).
const QUEUE_STATUSES = {
  download: ['pending', 'cloning'],
  processing: ['cloned', 'processing'],
};

// Ao clicar num card de status, já troca para a aba da fila correspondente.
const STATUS_TAB = {
  pending: 'download', cloning: 'download',
  cloned: 'processing', processing: 'processing', completed: 'processing',
  failed: 'download', cancelled: 'download',
};

const ScanStatusBadge = ({ status }) => {
  const { t } = useTranslation('common');
  const variants = {
    pending: { icon: Clock, className: 'bg-yellow-500/20 text-yellow-500 border-yellow-500/50' },
    cloning: { icon: Loader2, className: 'bg-blue-500/20 text-blue-500 border-blue-500/50', spin: true },
    cloned: { icon: DownloadCloud, className: 'bg-cyan-500/20 text-cyan-500 border-cyan-500/50' },
    processing: { icon: Cpu, className: 'bg-purple-500/20 text-purple-500 border-purple-500/50', spin: true },
    completed: { icon: CheckCircle, className: 'bg-green-500/20 text-green-500 border-green-500/50' },
    failed: { icon: XCircle, className: 'bg-red-500/20 text-red-500 border-red-500/50' },
    cancelled: { icon: StopCircle, className: 'bg-orange-500/20 text-orange-500 border-orange-500/50' },
  };
  const variant = variants[status] || variants.pending;
  const Icon = variant.icon;
  return (
    <Badge variant="outline" className={cn('gap-1', variant.className)}>
      <Icon className={cn('w-3 h-3', variant.spin && 'animate-spin')} />
      {t(`status.${status}`, { defaultValue: status })}
    </Badge>
  );
};

export default function GitCloneJobs() {
  const { t } = useTranslation('git-clone-jobs');
  const [jobs, setJobs] = useState([]);
  const [stats, setStats] = useState(null);
  const [loading, setLoading] = useState(false);
  const [activeFilter, setActiveFilter] = useState(null); // status card selecionado
  const [activeTab, setActiveTab] = useState('download'); // download | processing
  const isMounted = useRef(true);

  const loadJobs = useCallback(async () => {
    try {
      // Com filtro ativo, carrega o conjunto de status do card; senão, carrega os
      // status da ABA atual (assim a Fila de Processamento mostra os 'cloned' que
      // aguardam o gate, mesmo que fiquem fora das primeiras linhas por prioridade).
      const statuses = activeFilter
        ? (FILTER_STATUSES[activeFilter] || [activeFilter])
        : (QUEUE_STATUSES[activeTab] || []);
      const params = new URLSearchParams();
      params.set('status', statuses.join(','));
      params.set('limit', '500');
      const res = await axios.get(`${API}/git/jobs?${params.toString()}`);
      if (isMounted.current) setJobs(res.data?.jobs || []);
    } catch (e) {
      console.error(e);
    }
  }, [activeFilter, activeTab]);

  const loadStats = useCallback(async () => {
    try {
      const res = await axios.get(`${API}/git/jobs/stats`);
      if (isMounted.current) setStats(res.data);
    } catch (e) { /* noop */ }
  }, []);

  useEffect(() => {
    isMounted.current = true;
    const loadData = async () => {
      setLoading(true);
      await Promise.all([loadJobs(), loadStats()]);
      setLoading(false);
    };
    loadData();
    const interval = setInterval(() => {
      if (isMounted.current) { loadJobs(); loadStats(); }
    }, 5000);
    return () => { isMounted.current = false; clearInterval(interval); };
  }, [loadJobs, loadStats]);

  // Ao entrar/atualizar a tela: se a fila de Download está zerada e há itens na
  // fila de Processamento, abre já na aba de Processamento. Só uma vez por
  // montagem — depois disso o operador navega livre entre as abas.
  const didAutoSwitch = useRef(false);
  useEffect(() => {
    if (didAutoSwitch.current || !stats) return;
    didAutoSwitch.current = true;
    const dl = (stats.pending ?? 0) + (stats.cloning ?? 0);
    const proc = (stats.awaiting_processing ?? 0) + (stats.processing ?? 0);
    if (dl === 0 && proc > 0) setActiveTab('processing');
  }, [stats]);

  const act = async (fn, successMsg) => {
    try {
      await fn();
      if (successMsg) toast.success(successMsg);
      await Promise.all([loadJobs(), loadStats()]);
    } catch (e) {
      console.error(e);
      toast.error(t('toast.actionError'));
    }
  };

  const cancelJob = (id) => act(() => axios.post(`${API}/git/jobs/${id}/cancel`), t('toast.cancelled'));
  const retryJob = (id) => act(() => axios.post(`${API}/git/jobs/${id}/retry`), t('toast.retried'));
  const prioritize = (id) => act(() => axios.post(`${API}/git/jobs/${id}/prioritize`), t('toast.prioritized'));
  const cancelAll = () => act(() => axios.post(`${API}/git/jobs/cancel-all`), t('toast.cancelAllDone'));
  const retryFailed = () => act(() => axios.post(`${API}/git/jobs/retry-failed`), t('toast.retryFailedDone'));
  const processNow = () => act(() => axios.post(`${API}/git/processing/start-now`), t('toast.processNowDone'));
  const forceJob = (id) => act(() => axios.post(`${API}/git/jobs/${id}/force`), t('toast.forcedOne'));
  // "Executar novamente" por repositório, por fila.
  const reRunDownload = (guid) => act(() => axios.post(`${API}/git/repos/${guid}/retry`), t('toast.reRunDone'));
  const reRunProcessing = (guid) => act(() => axios.post(`${API}/git/repos/${guid}/reindex`), t('toast.reRunDone'));

  const fmtDate = (s) => s ? new Date(s).toLocaleString(dateLocale()) : '';
  const stepLabel = (s) => s ? t(`steps.${s}`, { defaultValue: s }) : '';

  const handleCardClick = (k) => {
    if (k === 'total') { setActiveFilter(null); return; }
    const next = activeFilter === k ? null : k;
    setActiveFilter(next);
    if (next && STATUS_TAB[next]) setActiveTab(STATUS_TAB[next]);
  };

  const downloadJobs = jobs.filter(j => j.queue === 'download');
  const processingJobs = jobs.filter(j => j.queue === 'processing');
  const rows = activeTab === 'download' ? downloadJobs : processingJobs;
  const gateOpen = stats ? stats.gate_open !== false : true;
  const inFlight = stats?.downloads_in_flight ?? 0;
  const awaiting = stats?.awaiting_processing ?? 0;
  // Contadores das abas: sem filtro, usam os TOTAIS reais do backend (stats), não
  // o tamanho da página carregada. Com filtro, refletem o subconjunto carregado.
  const downloadCount = activeFilter
    ? downloadJobs.length
    : (stats ? (stats.pending ?? 0) + (stats.cloning ?? 0) : 0);
  const processingCount = activeFilter
    ? processingJobs.length
    : (stats ? awaiting + (stats.processing ?? 0) : 0);

  const reRunnable = (j) => j.repo_guid && ['completed', 'failed', 'cancelled', 'cloned'].includes(j.status);

  const renderActions = (j, queue) => (
    <div className="flex justify-end gap-1">
      {/* Força individual: só para quem está represado pelo gate (cloned + não forçado) */}
      {queue === 'processing' && j.status === 'cloned' && !j.force && (
        <Button variant="ghost" size="icon" className="h-7 w-7 text-purple-500" onClick={() => forceJob(j.id)} title={t('actions.forceOne')}>
          <PlayCircle className="w-4 h-4" />
        </Button>
      )}
      {['pending', 'cloning', 'cloned', 'processing'].includes(j.status) && (
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => cancelJob(j.id)} title={t('actions.cancel')}>
          <X className="w-4 h-4" />
        </Button>
      )}
      {(j.status === 'pending' || j.status === 'cloned') && (
        <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => prioritize(j.id)} title={t('actions.prioritize')}>
          <ChevronUp className="w-4 h-4" />
        </Button>
      )}
      {reRunnable(j) ? (
        <Button
          variant="ghost" size="icon" className="h-7 w-7"
          onClick={() => (queue === 'processing' ? reRunProcessing(j.repo_guid) : reRunDownload(j.repo_guid))}
          title={t('actions.reRun')}
        >
          <RotateCcw className="w-4 h-4" />
        </Button>
      ) : (
        (j.status === 'failed' || j.status === 'cancelled') && (
          <Button variant="ghost" size="icon" className="h-7 w-7" onClick={() => retryJob(j.id)} title={t('actions.retry')}>
            <RotateCcw className="w-4 h-4" />
          </Button>
        )
      )}
    </div>
  );

  const TabButton = ({ id, icon: Icon, label, count }) => (
    <button
      onClick={() => setActiveTab(id)}
      className={cn(
        'pb-3 text-sm font-medium transition-colors relative flex items-center gap-2',
        activeTab === id ? 'text-primary' : 'text-muted-foreground hover:text-foreground',
      )}
      data-testid={`git-tab-${id}`}
    >
      <Icon className="w-4 h-4" />
      {label}
      <span className="text-xs bg-muted px-1.5 py-0.5 rounded">{count}</span>
      {activeTab === id && <div className="absolute bottom-0 left-0 right-0 h-0.5 bg-primary" />}
    </button>
  );

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <GitBranch className="w-7 h-7" />
          <div>
            <h1 className="text-2xl font-bold">{t('title')}</h1>
            <p className="text-muted-foreground text-sm">{t('subtitle')}</p>
          </div>
        </div>
        <div className="flex gap-2">
          <Button variant="outline" size="sm" onClick={cancelAll}><X className="w-4 h-4 mr-2" />{t('actions.cancelAll')}</Button>
          <Button variant="outline" size="sm" onClick={retryFailed}><RotateCcw className="w-4 h-4 mr-2" />{t('actions.retryFailed')}</Button>
          <Button variant="outline" size="icon" onClick={() => { loadJobs(); loadStats(); }}>
            <RefreshCw className={cn('w-4 h-4', loading && 'animate-spin')} />
          </Button>
        </div>
      </div>

      {stats && (
        <div className="grid grid-cols-2 md:grid-cols-4 lg:grid-cols-8 gap-4">
          {['total', 'pending', 'cloning', 'cloned', 'processing', 'completed', 'failed', 'cancelled'].map(k => {
            const cfg = STAT_STYLES[k];
            const Icon = cfg.icon;
            const count = stats[k] ?? 0;
            const isActive = k === 'total' ? activeFilter === null : activeFilter === k;
            return (
              <Card
                key={k}
                onClick={() => handleCardClick(k)}
                data-testid={`git-filter-${k}`}
                className={cn(
                  'cursor-pointer transition-all hover:shadow-md border-l-4',
                  cfg.border,
                  isActive
                    ? `ring-2 ${cfg.ring} border`
                    : 'border border-transparent hover:border-muted-foreground/30',
                )}
              >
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

      {/* Gate "download-primeiro": banner quando o processamento está represado */}
      {stats && !gateOpen && (
        <Card className="border-l-4 border-l-amber-500 border border-transparent bg-amber-500/5">
          <CardContent className="py-4 flex items-center justify-between gap-4">
            <div className="flex items-start gap-3">
              <Clock className="w-5 h-5 text-amber-500 mt-0.5" />
              <div>
                <p className="font-medium text-amber-600 dark:text-amber-400">{t('gate.title')}</p>
                <p className="text-sm text-muted-foreground">
                  {t('gate.description', { inFlight, awaiting })}
                </p>
              </div>
            </div>
            <Button variant="outline" size="sm" className="shrink-0 border-amber-500/50 text-amber-600 dark:text-amber-400"
              onClick={processNow} disabled={awaiting === 0}>
              <PlayCircle className="w-4 h-4 mr-2" />{t('actions.processNow')}
            </Button>
          </CardContent>
        </Card>
      )}

      {/* Filtro ativo */}
      {activeFilter && (
        <div className="flex items-center gap-2">
          <Badge variant="secondary" className="flex items-center gap-1">
            <Filter className="w-3 h-3" />
            {t('filterLabel')}: {t(`stats.${activeFilter}`)}
            <button onClick={() => setActiveFilter(null)} className="ml-1 hover:text-destructive">
              <X className="w-3 h-3" />
            </button>
          </Badge>
        </div>
      )}

      {/* Abas por fila */}
      <div className="border-b border-border">
        <div className="flex items-center gap-8">
          <TabButton id="download" icon={DownloadCloud} label={t('tabs.download')} count={downloadCount} />
          <TabButton id="processing" icon={Cpu} label={t('tabs.processing')} count={processingCount} />
          {stats && gateOpen && awaiting > 0 && (
            <Button variant="ghost" size="sm" className="ml-auto text-purple-500" onClick={processNow}>
              <PlayCircle className="w-4 h-4 mr-2" />{t('actions.processNow')}
            </Button>
          )}
        </div>
      </div>

      {/* Tabela da aba ativa */}
      <Card>
        <CardContent className="pt-6">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>{t('table.repo')}</TableHead>
                <TableHead>{t('table.status')}</TableHead>
                <TableHead>{t('table.step')}</TableHead>
                <TableHead className="text-right">{t('table.progress')}</TableHead>
                <TableHead className="text-right">{t('table.leaks')}</TableHead>
                <TableHead>{t('table.created')}</TableHead>
                <TableHead className="text-right">{t('table.actions')}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.length === 0 ? (
                <TableRow><TableCell colSpan={7} className="text-center text-muted-foreground py-8">{t('table.empty')}</TableCell></TableRow>
              ) : rows.map(j => (
                <TableRow key={j.id} data-testid="git-job-row">
                  <TableCell>
                    <div className="font-medium flex items-center gap-2">
                      {j.repo_full_name}
                      {j.force && (
                        <Badge variant="outline" className="gap-1 bg-purple-500/20 text-purple-500 border-purple-500/50">
                          <PlayCircle className="w-3 h-3" />{t('badges.forced')}
                        </Badge>
                      )}
                    </div>
                    {j.error_message && (
                      <TooltipProvider>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span className="inline-flex items-center gap-1 text-xs text-red-500 cursor-help">
                              <AlertTriangle className="w-3 h-3" />{String(j.error_message).slice(0, 40)}
                            </span>
                          </TooltipTrigger>
                          <TooltipContent className="max-w-md">{j.error_message}</TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                    )}
                  </TableCell>
                  <TableCell><ScanStatusBadge status={j.status} /></TableCell>
                  <TableCell>{stepLabel(j.current_step) && <Badge variant="outline">{stepLabel(j.current_step)}</Badge>}</TableCell>
                  <TableCell className="text-right font-mono text-sm">
                    {j.total_files ? `${j.processed_files}/${j.total_files}` : (j.processed_files || 0)}
                  </TableCell>
                  <TableCell className="text-right">
                    {j.leaks_found > 0
                      ? <span className="inline-flex items-center gap-1 text-red-500"><AlertTriangle className="w-3 h-3" />{j.leaks_found}</span>
                      : <span className="text-muted-foreground">0</span>}
                  </TableCell>
                  <TableCell className="text-sm text-muted-foreground">{fmtDate(j.created_at)}</TableCell>
                  <TableCell className="text-right">{renderActions(j, activeTab)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </CardContent>
      </Card>
    </div>
  );
}
