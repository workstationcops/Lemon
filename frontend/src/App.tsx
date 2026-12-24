import {Suspense, lazy, useCallback, useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Center} from '@astryxdesign/core/Center';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {Spinner} from '@astryxdesign/core/Spinner';
import {VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {useMediaQuery} from '@astryxdesign/core/hooks';
import {ExclamationTriangleIcon} from '@heroicons/react/24/outline';
import {DeadlineNudgeBanner} from './components/DeadlineNudgeBanner';
import {RouteLoader} from './components/RouteLoader';
import {SampleModeBanner} from './components/SampleModeBanner';
import {LemonShell} from './layout/LemonShell';
import {apiGet, apiPost, apiPostStream, dismissDeadlineNudge, getDeadlineNudges, leaveSample, listWorkspaceCompanies, removeSampleEntries} from './lib/api';
import {
  buildFilingPeriodOptions,
  getFilingPeriod,
  isValidReturnPeriod,
} from './lib/constants';
import {placeOfCloseStep} from './lib/closeSteps';
import {describeUpload, routeUploadedFile} from './lib/fileRouter';
import {runBulkUploadBatch, type BulkUploadSummary} from './lib/bulkUpload';
import {extractDroppedFiles} from './lib/folderIntake';
import type {
  AgentTraceStep,
  BrowserTaskView,
  DeadlineNudgeItem,
  FounderAssistResponse,
  FounderInboxResponse,
  HelperId,
  MoneyTab,
  MonthlyCloseStep,
  NavDestination,
  SetupSection,
  WorkspaceCompaniesResponse,
  WorkspaceStateResponse,
} from './lib/types';
import type {SalesPairSeed} from './components/SalesPairDialog';
import type {AskTurn} from './pages/AskLemonPage';

const WelcomeWizard = lazy(() =>
  import('./components/WelcomeWizard').then((m) => ({default: m.WelcomeWizard})),
);
const HomePage = lazy(() =>
  import('./pages/HomePage').then((m) => ({default: m.HomePage})),
);
const AskLemonPage = lazy(() =>
  import('./pages/AskLemonPage').then((m) => ({default: m.AskLemonPage})),
);
const TodoInboxPage = lazy(() =>
  import('./pages/TodoInboxPage').then((m) => ({default: m.TodoInboxPage})),
);
const MoneyAndTaxPage = lazy(() =>
  import('./pages/MoneyAndTaxPage').then((m) => ({default: m.MoneyAndTaxPage})),
);
const SetupPage = lazy(() =>
  import('./pages/SetupPage').then((m) => ({default: m.SetupPage})),
);
const CompanySwitcherDialog = lazy(() =>
  import('./components/CompanySwitcherDialog').then((m) => ({
    default: m.CompanySwitcherDialog,
  })),
);
const SalesPairDialog = lazy(() =>
  import('./components/SalesPairDialog').then((m) => ({default: m.SalesPairDialog})),
);
const BulkUploadDialog = lazy(() =>
  import('./components/BulkUploadDialog').then((m) => ({default: m.BulkUploadDialog})),
);

interface AppProps {
  colorMode: 'light' | 'dark';
  onChangeColorMode: (mode: 'light' | 'dark') => void;
}

const NAV_DESTINATIONS: NavDestination[] = ['home', 'ask', 'todo', 'money', 'setup'];
const MONEY_TABS: MoneyTab[] = ['this_month', 'filing', 'tds', 'helpers'];
const SETUP_SECTIONS: SetupSection[] = [
  'business',
  'connections',
  'uploads',
  'ai',
  'ca',
  'preferences',
];
const CHAT_OPEN_KEY = 'lemon-chat-open';

function readLemonUrlState(): {
  nav: NavDestination;
  moneyTab: MoneyTab;
  setupSection: SetupSection;
} {
  if (typeof window === 'undefined') {
    return {nav: 'home', moneyTab: 'this_month', setupSection: 'business'};
  }
  const params = new URLSearchParams(window.location.search);
  const hashParts = window.location.hash.replace(/^#\/?/, '').split('/');
  const navRaw = params.get('nav') || hashParts[0] || 'home';
  const nav = (NAV_DESTINATIONS as string[]).includes(navRaw)
    ? (navRaw as NavDestination)
    : 'home';
  const tabRaw =
    params.get('tab') || (nav === 'money' ? hashParts[1] : '') || 'this_month';
  const moneyTab = (MONEY_TABS as string[]).includes(tabRaw)
    ? (tabRaw as MoneyTab)
    : 'this_month';
  const sectionRaw =
    params.get('section') || (nav === 'setup' ? hashParts[1] : '') || 'business';
  const setupSection = (SETUP_SECTIONS as string[]).includes(sectionRaw)
    ? (sectionRaw as SetupSection)
    : 'business';
  return {nav, moneyTab, setupSection};
}

function buildLemonUrl(
  nav: NavDestination,
  moneyTab: MoneyTab,
  setupSection: SetupSection,
): string {
  const params = new URLSearchParams();
  if (nav !== 'home') {
    params.set('nav', nav);
  }
  if (nav === 'money' && moneyTab !== 'this_month') {
    params.set('tab', moneyTab);
  }
  if (nav === 'setup' && setupSection !== 'business') {
    params.set('section', setupSection);
  }
  const query = params.toString();
  return `${window.location.pathname}${query ? `?${query}` : ''}`;
}

export function App({colorMode, onChangeColorMode}: AppProps) {
  const showToast = useToast();
  const [inbox, setInbox] = useState<FounderInboxResponse | null>(null);
  const [workspace, setWorkspace] = useState<WorkspaceStateResponse | null>(null);
  const [companiesData, setCompaniesData] = useState<WorkspaceCompaniesResponse | null>(null);
  const [companySwitcherOpen, setCompanySwitcherOpen] = useState(false);
  const [activeNav, setActiveNav] = useState<NavDestination>(
    () => readLemonUrlState().nav,
  );
  const [moneyTab, setMoneyTab] = useState<MoneyTab>(
    () => readLemonUrlState().moneyTab,
  );
  const [activeHelper, setActiveHelper] = useState<HelperId | null>(null);
  const [setupSection, setSetupSection] = useState<SetupSection>(
    () => readLemonUrlState().setupSection,
  );
  const [activeReturnPeriod, setActiveReturnPeriod] = useState<string>(() =>
    getFilingPeriod(),
  );
  const [bootError, setBootError] = useState<string | null>(null);
  const [isBootLoading, setIsBootLoading] = useState(true);

  // Wide windows show Ask Lemon beside the page, narrow ones as a page of its own.
  const hasRoomForChat = useMediaQuery('(min-width: 1024px)');
  const isMediumWindow = useMediaQuery('(max-width: 1499px)');
  const [isChatOpen, setIsChatOpen] = useState(
    () => window.localStorage.getItem(CHAT_OPEN_KEY) === '1',
  );
  const isChatBeside = hasRoomForChat && isChatOpen && activeNav !== 'ask';
  const isChatVisible = isChatBeside || activeNav === 'ask';
  const [todoFocusId, setTodoFocusId] = useState('');
  const [filingStep, setFilingStep] = useState<number | null>(null);
  const [filesFromWelcome, setFilesFromWelcome] = useState<File[]>([]);

  const [turns, setTurns] = useState<AskTurn[]>([]);
  const chatHydratedRef = useRef(false);
  const periodTouchedRef = useRef(false);
  const hasLoadedRef = useRef(false);
  const initialLoadStartedRef = useRef(false);
  const [isBusy, setIsBusy] = useState(false);
  const [isLeavingSample, setIsLeavingSample] = useState(false);
  const [isRemovingSampleEntries, setIsRemovingSampleEntries] = useState(false);
  const [deadlineNudges, setDeadlineNudges] = useState<DeadlineNudgeItem[]>([]);
  const [isDismissingNudge, setIsDismissingNudge] = useState(false);
  const [salesSeed, setSalesSeed] = useState<SalesPairSeed | null>(null);
  const [bulkOpen, setBulkOpen] = useState(false);
  const [bulkRunning, setBulkRunning] = useState(false);
  const bulkRunningRef = useRef(false);
  const [bulkSummary, setBulkSummary] = useState<BulkUploadSummary | null>(null);
  const [isDraggingFiles, setIsDraggingFiles] = useState(false);
  const dragDepthRef = useRef(0);

  const refreshState = useCallback(async () => {
    if (!hasLoadedRef.current) {
      setIsBootLoading(true);
      setBootError(null);
    }
    const [inboxRes, wsRes, compRes, nudgeRes] = await Promise.all([
      apiGet<FounderInboxResponse>('/api/v1/founder/inbox'),
      apiGet<WorkspaceStateResponse>('/api/v1/workspace/state'),
      listWorkspaceCompanies(),
      getDeadlineNudges(),
    ]);
    if (!inboxRes.ok || !wsRes.ok) {
      const errMsg =
        inboxRes.error ||
        wsRes.error ||
        'Could not reach Lemon right now. Check that the local Lemon server is running and try again.';
      if (!hasLoadedRef.current) {
        setBootError(errMsg);
        setIsBootLoading(false);
        return;
      }
      showToast({body: errMsg, type: 'error', uniqueID: 'refresh-err'});
      return;
    }
    setInbox(inboxRes.data);
    setWorkspace(wsRes.data);
    if (compRes.ok) {
      setCompaniesData(compRes.data);
    }
    if (nudgeRes.ok && Array.isArray(nudgeRes.data.active_nudges)) {
      setDeadlineNudges(nudgeRes.data.active_nudges);
    }
    hasLoadedRef.current = true;
    setBootError(null);
    setIsBootLoading(false);
    if (!chatHydratedRef.current) {
      setTurns(
        wsRes.data.chat_messages.map((m, i, all) => ({
          id: m.msg_id,
          role: m.role,
          content: m.content,
          caDetails:
            m.citations && m.citations.length > 0
              ? m.citations.map((c) => `${c.label}: ${c.value} (${c.source})`).join(' | ')
              : undefined,
          // The buttons of an action card are not saved. Asking again makes them with today's figures.
          askAgain:
            m.mode === 'deterministic_action_preview' && all[i - 1]?.role === 'user'
              ? all[i - 1].content
              : undefined,
        })),
      );
      chatHydratedRef.current = true;
      // A website task goes on while the page is reloaded, so show it again.
      const running = await apiGet<{task: BrowserTaskView | null}>('/api/v1/browser/tasks/current');
      const task = running.ok ? running.data.task : null;
      if (task) {
        setTurns((prev) => [
          ...prev,
          {id: `u-${task.task_id}`, role: 'user', content: task.goal},
          {
            id: `a-${task.task_id}`,
            role: 'assistant',
            content: '',
            cardType: 'browser_task',
            cardData: {taskId: task.task_id},
          },
        ]);
      }
    }
    if (!periodTouchedRef.current) {
      const savedPeriod = wsRes.data.available_return_periods?.[0];
      if (wsRes.data.seeded && savedPeriod && isValidReturnPeriod(savedPeriod)) {
        setActiveReturnPeriod(savedPeriod);
      } else {
        setActiveReturnPeriod((prev) =>
          isValidReturnPeriod(prev) ? prev : getFilingPeriod(),
        );
      }
    }
  }, [showToast]);

  useEffect(() => {
    if (deadlineNudges.length === 0) return;
    try {
      if (window.localStorage.getItem('lemon_desktop_deadline_notifications') !== '1') {
        return;
      }
      if (typeof Notification === 'undefined' || Notification.permission !== 'granted') {
        return;
      }
      const todayKey = new Date().toISOString().slice(0, 10);
      const raw = window.localStorage.getItem('lemon_notified_nudges');
      const sentMap: Record<string, string> = raw ? (JSON.parse(raw) as Record<string, string>) : {};
      let changed = false;
      for (const nudge of deadlineNudges) {
        if (sentMap[nudge.nudge_key] === todayKey) continue;
        new Notification(nudge.title, {body: nudge.description});
        sentMap[nudge.nudge_key] = todayKey;
        changed = true;
      }
      if (changed) {
        window.localStorage.setItem('lemon_notified_nudges', JSON.stringify(sentMap));
      }
    } catch {
      // Ignore notification / localStorage failures silently
    }
  }, [deadlineNudges]);

  function setChatOpen(isOpen: boolean) {
    setIsChatOpen(isOpen);
    window.localStorage.setItem(CHAT_OPEN_KEY, isOpen ? '1' : '0');
  }

  function openChat() {
    if (hasRoomForChat) {
      setChatOpen(true);
    } else {
      setActiveNav('ask');
    }
  }

  function handleToggleChat() {
    if (isChatBeside) {
      setChatOpen(false);
    } else if (activeNav !== 'ask') {
      openChat();
    }
  }

  function handleJumpToNav(dest: NavDestination) {
    if (dest === 'ask') {
      openChat();
    } else if (dest === 'todo') {
      openTodo();
    } else if (dest === 'setup') {
      openSetup('business');
    } else {
      setActiveNav(dest);
    }
  }

  function openTodo(itemId = '') {
    setTodoFocusId(itemId);
    setActiveNav('todo');
  }

  function openFiling(step: number | null = null) {
    setFilingStep(step);
    setMoneyTab('filing');
    setActiveNav('money');
  }

  function openSetup(section: SetupSection) {
    setSetupSection(section);
    setActiveNav('setup');
  }

  function handleSelectCloseStep(step: MonthlyCloseStep) {
    const place = placeOfCloseStep(step);
    if (place.page === 'todo') {
      openTodo();
    } else if (place.page === 'setup') {
      openSetup(place.section);
    } else if (place.page === 'filing') {
      openFiling(place.step);
    } else {
      setMoneyTab('this_month');
      setActiveNav('money');
    }
  }

  function handleDeadlineNudgeAction(nudge: DeadlineNudgeItem) {
    if (nudge.return_period && isValidReturnPeriod(nudge.return_period)) {
      handleChangeReturnPeriod(nudge.return_period);
    }
    if (nudge.action_nav === 'todo') {
      setActiveNav('todo');
      return;
    }
    if (nudge.action_tab === 'tds') {
      setMoneyTab('tds');
      setActiveNav('money');
      return;
    }
    if (nudge.action_tab === 'filing') {
      openFiling();
      return;
    }
    setMoneyTab('this_month');
    setActiveNav('money');
  }

  async function handleDismissDeadlineNudge(
    nudgeKey: string,
    mode: 'snooze_1d' | 'done_for_month',
  ) {
    setIsDismissingNudge(true);
    const res = await dismissDeadlineNudge(nudgeKey, mode);
    setIsDismissingNudge(false);
    if (!res.ok) {
      showToast({
        body: res.data.error || res.error || 'Could not update reminder right now.',
        type: 'error',
        uniqueID: 'nudge-dismiss-err',
      });
      return;
    }
    setDeadlineNudges((prev) => prev.filter((n) => n.nudge_key !== nudgeKey));
    showToast({
      body:
        mode === 'done_for_month'
          ? 'Marked done for this month.'
          : 'Snoozed reminder until tomorrow.',
      type: 'info',
      uniqueID: `nudge-dismiss-${nudgeKey}`,
    });
  }

  useEffect(() => {
    if (initialLoadStartedRef.current) {
      return;
    }
    initialLoadStartedRef.current = true;
    void refreshState();
  }, [refreshState]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    if (params.get('gmail_connected') === '1') {
      setSetupSection('connections');
      setActiveNav('setup');
      if (params.get('status') === 'success') {
        showToast({
          body: 'Your Gmail inbox is connected. You can add another one or bring in bills.',
          type: 'info',
          uniqueID: 'gmail-oauth-return',
        });
      }
      window.history.replaceState({}, '', window.location.pathname);
      // This is the sign-in tab. The Lemon tab that opened it is waiting and shows the inbox.
      // Where the browser does not let it close, it stays open on the same Setup page.
      if (params.get('status') === 'success') {
        window.close();
      }
    }
  }, [showToast]);

  useEffect(() => {
    const targetUrl = buildLemonUrl(activeNav, moneyTab, setupSection);
    const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (currentUrl !== targetUrl) {
      window.history.pushState(
        {nav: activeNav, moneyTab, setupSection},
        '',
        targetUrl,
      );
    }
  }, [activeNav, moneyTab, setupSection]);

  useEffect(() => {
    const handlePopState = () => {
      const next = readLemonUrlState();
      setActiveNav(next.nav);
      setMoneyTab(next.moneyTab);
      setSetupSection(next.setupSection);
    };
    window.addEventListener('popstate', handlePopState);
    return () => window.removeEventListener('popstate', handlePopState);
  }, []);

  /** Lemon does this on a website. The card in the chat shows it at work. */
  async function startBrowserTask(goal: string, turnId: string) {
    const res = await apiPost<BrowserTaskView & {reason?: string}>('/api/v1/browser/tasks', {goal});
    setTurns((prev) =>
      prev.map((t) =>
        t.id === turnId
          ? {
              ...t,
              isStreaming: false,
              traceSteps: [],
              cardType: 'browser_task',
              cardData: {taskId: res.data.task_id ?? '', reason: res.data.reason ?? ''},
              content: res.data.task_id
                ? ''
                : res.error || 'Lemon could not open the browser. Please try again.',
            }
          : t,
      ),
    );
  }

  async function handleAsk(question: string, isForBrowser = false) {
    const clean = question.trim();
    if (!clean) {
      return;
    }
    const nowTag = Date.now();
    const userTurn: AskTurn = {
      id: `u-${nowTag}`,
      role: 'user',
      content: clean,
    };
    const asstId = `a-${nowTag}`;
    const streamingTurn: AskTurn = {
      id: asstId,
      role: 'assistant',
      content: '',
      isStreaming: true,
      traceSteps: [{id: 'init', status: 'running', title: 'Thinking…'}],
    };
    setTurns((prev) => [...prev, userTurn, streamingTurn]);
    if (activeNav !== 'ask') {
      openChat();
    }
    if (isForBrowser) {
      await startBrowserTask(clean, asstId);
      return;
    }
    setIsBusy(true);

    const mergeStep = (
      prevSteps: AgentTraceStep[] = [],
      incoming: AgentTraceStep,
    ): AgentTraceStep[] => {
      const base = prevSteps.filter((s) => s.id !== 'init');
      const idx = base.findIndex((s) => s.id === incoming.id);
      if (idx >= 0) {
        const copy = [...base];
        copy[idx] = incoming;
        return copy;
      }
      return [...base, incoming];
    };

    await apiPostStream<FounderAssistResponse>(
      '/api/v1/founder/assist/stream',
      {question: clean},
      {
        onStep: (step) => {
          setTurns((prev) =>
            prev.map((t) =>
              t.id === asstId ? {...t, traceSteps: mergeStep(t.traceSteps, step)} : t,
            ),
          );
        },
        onResult: (res) => {
          setIsBusy(false);
          if (res.data.card_type === 'browser_task' && !res.data.card_data?.reason) {
            void startBrowserTask(clean, asstId);
            return;
          }
          setTurns((prev) =>
            prev.map((t) =>
              t.id === asstId
                ? {
                    ...t,
                    isStreaming: false,
                    traceSteps: (t.traceSteps ?? []).filter((s) => s.id !== 'init'),
                    content:
                      res.data.reply ||
                      res.error ||
                      'I checked your workspace, please try rephrasing that slightly.',
                    cardType: res.data.card_type || '',
                    cardData: res.data.card_data || {},
                    caDetails: res.data.ca_details || '',
                    followups: res.data.suggested_followups || [],
                  }
                : t,
            ),
          );
          void refreshState();
        },
        onError: (message) => {
          setIsBusy(false);
          setTurns((prev) =>
            prev.map((t) =>
              t.id === asstId
                ? {
                    ...t,
                    isStreaming: false,
                    traceSteps: (t.traceSteps ?? []).filter((s) => s.id !== 'init'),
                    content: message,
                  }
                : t,
            ),
          );
        },
      },
    );
  }

  async function runBulkFiles(files: File[]) {
    if (!inbox || files.length === 0) {
      return;
    }
    if (bulkRunningRef.current) {
      showToast({
        body: 'Lemon is still reading the last files. Add these when it is done.',
        type: 'info',
        uniqueID: 'bulk-busy',
      });
      return;
    }
    bulkRunningRef.current = true;
    setBulkOpen(true);
    setBulkRunning(true);
    setBulkSummary(null);
    setIsBusy(true);
    let finalSummary: BulkUploadSummary;
    try {
      finalSummary = await runBulkUploadBatch(files, inbox.brand_profile, (snapshot) =>
        setBulkSummary(snapshot),
      );
    } finally {
      bulkRunningRef.current = false;
      setBulkRunning(false);
      setIsBusy(false);
    }
    setTurns((prev) => [
      ...prev,
      {
        id: `u-bulk-${Date.now()}`,
        role: 'user',
        content: `Uploaded ${files.length} file${files.length === 1 ? '' : 's'} together`,
      },
      {
        id: `a-bulk-${Date.now()}`,
        role: 'assistant',
        content: `Read ${finalSummary.totalCount} files: ${finalSummary.successCount} done, ${finalSummary.warningCount} to check, ${finalSummary.errorCount} not added.`,
        cardType: 'file_result',
        cardData: {
          status:
            finalSummary.errorCount > 0 && finalSummary.successCount === 0
              ? 'error'
              : finalSummary.warningCount > 0 || finalSummary.errorCount > 0
                ? 'warning'
                : 'success',
          is_in_todo: finalSummary.todoCount > 0,
        },
      },
    ]);
    await refreshState();
  }

  async function handleDropFiles(files: File[]) {
    if (!inbox || files.length === 0) {
      return;
    }
    if (files.length >= 2) {
      await runBulkFiles(files);
      return;
    }
    setIsBusy(true);
    for (const file of files) {
      setTurns((prev) => [
        ...prev,
        {
          id: `u-file-${Date.now()}-${file.name}`,
          role: 'user',
          content: `Uploaded ${file.name}`,
        },
      ]);
      const outcome = await routeUploadedFile(file, inbox.brand_profile);
      if (outcome.kind === 'sales_csv_pair_needed') {
        setSalesSeed({
          slot: outcome.slot,
          filename: outcome.filename,
          csvText: outcome.csvText,
        });
        setTurns((prev) => [
          ...prev,
          {
            id: `a-file-${Date.now()}-${file.name}`,
            role: 'assistant',
            content: `Got ${outcome.filename}. Pair it with your Shopify / courier / gateway sheets in the dialog to match every rupee.`,
          },
        ]);
      } else {
        const notice = describeUpload(outcome);
        const content = `${notice.title}. ${notice.message}`;
        setTurns((prev) => [
          ...prev,
          {
            id: `a-file-${Date.now()}-${file.name}`,
            role: 'assistant',
            content,
            cardType: 'file_result',
            cardData: {status: notice.status, is_in_todo: notice.isInTodo},
            caDetails: outcome.kind === 'unsupported' ? undefined : outcome.caDetails,
          },
        ]);
        if (!isChatVisible) {
          // The chat is not on screen, so say it where the founder is.
          showToast({
            body: content,
            type: notice.status === 'error' ? 'error' : 'info',
            uniqueID: `upload-${file.name}`,
          });
        }
      }
    }
    setIsBusy(false);
    await refreshState();
  }

  function handleChangeReturnPeriod(period: string) {
    if (!period) {
      return;
    }
    periodTouchedRef.current = true;
    setActiveReturnPeriod(period);
  }

  async function handleCompanyOrGstinChanged(message: string) {
    chatHydratedRef.current = false;
    periodTouchedRef.current = false;
    setTurns([]);
    setActiveReturnPeriod(getFilingPeriod());
    await refreshState();
    showToast({body: message, type: 'info', uniqueID: 'company-switch-ok'});
  }

  async function handleWorkspaceReplaced() {
    chatHydratedRef.current = false;
    periodTouchedRef.current = false;
    setTurns([]);
    setActiveReturnPeriod(getFilingPeriod());
    await refreshState();
  }

  async function handleLeaveSample() {
    setIsLeavingSample(true);
    const res = await leaveSample();
    setIsLeavingSample(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not switch back to your own business right now.',
        type: 'error',
        uniqueID: 'leave-sample-err',
      });
      return;
    }
    chatHydratedRef.current = false;
    periodTouchedRef.current = false;
    setTurns([]);
    setActiveReturnPeriod(getFilingPeriod());
    showToast({
      body: 'Back to your own business. Your books are exactly where you left them.',
      type: 'info',
      uniqueID: 'leave-sample-ok',
    });
    await refreshState();
  }

  async function handleRemoveSampleEntries() {
    setIsRemovingSampleEntries(true);
    const res = await removeSampleEntries({confirm: true});
    setIsRemovingSampleEntries(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not remove the old sample entries right now.',
        type: 'error',
        uniqueID: 'remove-sample-err',
      });
      return;
    }
    showToast({
      body: 'Removed only the old sample entries. Your own books are untouched.',
      type: 'info',
      uniqueID: 'remove-sample-ok',
    });
    await refreshState();
  }

  const handleDropFilesRef = useRef(handleDropFiles);
  handleDropFilesRef.current = handleDropFiles;

  // Files chosen on the welcome screens wait until the new business details are loaded.
  useEffect(() => {
    if (filesFromWelcome.length > 0 && inbox && !inbox.needs_onboarding) {
      setFilesFromWelcome([]);
      void handleDropFilesRef.current(filesFromWelcome);
    }
  }, [filesFromWelcome, inbox]);

  useEffect(() => {
    const isFileDrag = (e: DragEvent) =>
      Boolean(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'));

    const onDragEnter = (e: DragEvent) => {
      if (!isFileDrag(e)) return;
      dragDepthRef.current += 1;
      setIsDraggingFiles(true);
    };
    const onDragOver = (e: DragEvent) => {
      if (!isFileDrag(e)) return;
      e.preventDefault();
    };
    const onDragLeave = (e: DragEvent) => {
      if (!isFileDrag(e)) return;
      dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
      if (dragDepthRef.current === 0) {
        setIsDraggingFiles(false);
      }
    };
    const onDrop = (e: DragEvent) => {
      if (!isFileDrag(e)) return;
      dragDepthRef.current = 0;
      setIsDraggingFiles(false);
      if (e.defaultPrevented || !e.dataTransfer) return;
      e.preventDefault();
      void extractDroppedFiles(e.dataTransfer).then((dropped) => {
        if (dropped.length > 0) {
          void handleDropFilesRef.current(dropped);
        }
      });
    };
    window.addEventListener('dragenter', onDragEnter);
    window.addEventListener('dragover', onDragOver);
    window.addEventListener('dragleave', onDragLeave);
    window.addEventListener('drop', onDrop);
    return () => {
      window.removeEventListener('dragenter', onDragEnter);
      window.removeEventListener('dragover', onDragOver);
      window.removeEventListener('dragleave', onDragLeave);
      window.removeEventListener('drop', onDrop);
    };
  }, []);

  if (!inbox || !workspace) {
    if (!bootError && isBootLoading) {
      return (
        <Center height="100dvh">
          <VStack gap={3} hAlign="center">
            <Spinner size="md" />
            <Text color="secondary">Opening Lemon…</Text>
          </VStack>
        </Center>
      );
    }
    const displayBootError =
      bootError ||
      'Could not reach Lemon right now. Check that the local Lemon server is running and try again.';
    return (
      <Center height="100dvh">
        <EmptyState
          icon={<Icon icon={ExclamationTriangleIcon} size="lg" />}
          title="Couldn't open Lemon"
          description={displayBootError}
          actions={
            <Button
              label="Try again"
              variant="primary"
              isLoading={isBootLoading}
              onClick={() => void refreshState()}
            />
          }
        />
      </Center>
    );
  }

  if (inbox.needs_onboarding) {
    return (
      <Suspense fallback={<RouteLoader fullScreen label="Opening setup…" />}>
        <WelcomeWizard
          initialProfile={inbox.brand_profile}
          onFinished={(filesToAdd) => {
            setTurns([]);
            chatHydratedRef.current = false;
            periodTouchedRef.current = false;
            setActiveNav('home');
            setFilesFromWelcome(filesToAdd);
            void refreshState();
          }}
          onSeededSample={() => {
            setTurns([]);
            chatHydratedRef.current = false;
            periodTouchedRef.current = false;
            setActiveNav('home');
            void refreshState();
          }}
        />
      </Suspense>
    );
  }

  const isSampleMode = Boolean(workspace.is_sample_company);
  const companiesCount = companiesData?.companies.length ?? 1;
  const currentCompanyId =
    companiesData?.active_company_id || inbox.brand_profile.brand_id || 'default';
  const activeGstinsCount = companiesData?.gstins_by_company?.[currentCompanyId]?.length ?? 0;
  const periodOptions = buildFilingPeriodOptions(
    workspace.available_return_periods ?? [],
    activeReturnPeriod,
  );

  const renderChat = (isPanel: boolean) => (
    <Suspense fallback={<RouteLoader label="Opening Ask Lemon…" />}>
      <AskLemonPage
        isPanel={isPanel}
        onClosePanel={isPanel ? () => setChatOpen(false) : undefined}
        onOpenFullPage={isPanel ? () => setActiveNav('ask') : undefined}
        profile={inbox.brand_profile}
        isSampleMode={workspace.seeded}
        activeReturnPeriod={activeReturnPeriod}
        turns={turns}
        isBusy={isBusy}
        onAsk={(q, isForBrowser) => void handleAsk(q, isForBrowser)}
        onDropFiles={(files) => void handleDropFiles(files)}
        onClearLocalChat={() => setTurns([])}
        onMutated={refreshState}
        onJumpToNav={handleJumpToNav}
        onOpenSetup={openSetup}
        onOpenFiling={() => openFiling()}
        onOpenHelper={(helper) => {
          setMoneyTab('helpers');
          setActiveHelper(helper);
          setActiveNav('money');
        }}
      />
    </Suspense>
  );

  return (
    <>
      <LemonShell
        activeNav={activeNav}
        pendingCount={inbox.snapshot.pending_count}
        profile={inbox.brand_profile}
        activeReturnPeriod={activeReturnPeriod}
        periodOptions={periodOptions}
        companiesCount={companiesCount}
        activeGstinsCount={activeGstinsCount}
        onChangeReturnPeriod={handleChangeReturnPeriod}
        onOpenCompanySwitcher={() => setCompanySwitcherOpen(true)}
        banner={
          <VStack gap={0}>
            <SampleModeBanner
              isSampleCompany={isSampleMode}
              sampleEntriesCount={workspace.sample_entries_count ?? 0}
              isLeavingSample={isLeavingSample}
              isRemovingSampleEntries={isRemovingSampleEntries}
              onLeaveSample={() => void handleLeaveSample()}
              onRemoveSampleEntries={() => void handleRemoveSampleEntries()}
            />
            {!isSampleMode && deadlineNudges.length > 0 && (
              <DeadlineNudgeBanner
                nudges={deadlineNudges}
                isDismissing={isDismissingNudge}
                onAction={handleDeadlineNudgeAction}
                onDismiss={(key, mode) => void handleDismissDeadlineNudge(key, mode)}
              />
            )}
            {isDraggingFiles && (
              <Banner
                status="info"
                collapsible={false}
                title="Drop bills, Excel/CSV files, or a whole folder"
                description="Lemon will sort each file automatically and match payouts and tax credits in the right order."
              />
            )}
          </VStack>
        }
        chatPanel={isChatBeside ? renderChat(true) : null}
        onToggleChat={handleToggleChat}
        onSelectNav={(dest) => {
          setTodoFocusId('');
          setActiveNav(dest);
        }}>
        <Suspense fallback={<RouteLoader label="Opening view…" />}>
          {activeNav === 'home' && (
            <HomePage
              inbox={inbox}
              workspace={workspace}
              activeReturnPeriod={activeReturnPeriod}
              isChatOpen={isChatBeside}
              onOpenTodo={openTodo}
              onOpenFiling={openFiling}
              onOpenMoney={() => {
                setMoneyTab('this_month');
                setActiveNav('money');
              }}
              onOpenConnections={() => openSetup('connections')}
              onOpenChat={openChat}
              onSelectCloseStep={handleSelectCloseStep}
              onDropFiles={(files) => void handleDropFiles(files)}
            />
          )}

          {activeNav === 'ask' && renderChat(false)}

        {activeNav === 'todo' && (
          <TodoInboxPage
            inbox={inbox}
            onMutated={refreshState}
            onJumpToMoneyTab={(tab, helper, returnPeriod) => {
              if (returnPeriod) {
                handleChangeReturnPeriod(returnPeriod);
              }
              setMoneyTab(tab);
              setActiveHelper(helper ?? null);
              setActiveNav('money');
            }}
            onJumpToNav={handleJumpToNav}
            onOpenSetup={openSetup}
            focusItemId={todoFocusId}
            isCompact={isChatBeside && isMediumWindow}
          />
        )}

        {activeNav === 'money' && (
          <MoneyAndTaxPage
            activeTab={moneyTab}
            activeHelper={activeHelper}
            inbox={inbox}
            workspace={workspace}
            activeReturnPeriod={activeReturnPeriod}
            onChangeReturnPeriod={handleChangeReturnPeriod}
            onChangeTab={(tab) => setMoneyTab(tab)}
            onSelectHelper={(h) => setActiveHelper(h)}
            onDropFiles={(files) => void handleDropFiles(files)}
            onMutated={refreshState}
            requestedFilingStep={filingStep}
            onClearFilingStep={() => setFilingStep(null)}
            onJumpToNav={handleJumpToNav}
            onOpenSetup={openSetup}
          />
        )}

        {activeNav === 'setup' && (
          <SetupPage
            activeSection={setupSection}
            profile={inbox.brand_profile}
            workspace={workspace}
            colorMode={colorMode}
            activeReturnPeriod={activeReturnPeriod}
            companiesData={companiesData}
            isCompact={isChatBeside && isMediumWindow}
            onChangeSection={setSetupSection}
            onChangeColorMode={onChangeColorMode}
            onOpenCompanySwitcher={() => setCompanySwitcherOpen(true)}
            onMutated={refreshState}
            onWorkspaceReplaced={handleWorkspaceReplaced}
          />
          )}
        </Suspense>
      </LemonShell>

      {companySwitcherOpen && (
        <Suspense fallback={null}>
          <CompanySwitcherDialog
            isOpen={companySwitcherOpen}
            companiesData={companiesData}
            activeProfile={inbox.brand_profile}
            onClose={() => setCompanySwitcherOpen(false)}
            onCompanyOrGstinChanged={handleCompanyOrGstinChanged}
            onOpenBusinessSetup={() => {
              setCompanySwitcherOpen(false);
              openSetup('business');
            }}
          />
        </Suspense>
      )}

      {salesSeed !== null && (
        <Suspense fallback={null}>
          <SalesPairDialog
            isOpen={salesSeed !== null}
            initialSeed={salesSeed}
            profile={inbox.brand_profile}
            onClose={() => setSalesSeed(null)}
            onCompleted={(summaryText) => {
              setTurns((prev) => [
                ...prev,
                {
                  id: `a-sales-${Date.now()}`,
                  role: 'assistant',
                  content: summaryText,
                },
              ]);
              void refreshState();
            }}
          />
        </Suspense>
      )}
      {bulkOpen && (
        <Suspense fallback={null}>
          <BulkUploadDialog
            isOpen={bulkOpen}
            isRunning={bulkRunning}
            summary={bulkSummary}
            onAddMoreFiles={(more) => void runBulkFiles(more)}
            onOpenTodo={() => openTodo()}
            onOpenMoney={() => setActiveNav('money')}
            onClose={() => setBulkOpen(false)}
          />
        </Suspense>
      )}
    </>
  );
}
