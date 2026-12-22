import {Suspense, lazy, useCallback, useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Center} from '@astryxdesign/core/Center';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {Spinner} from '@astryxdesign/core/Spinner';
import {VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {ExclamationTriangleIcon} from '@heroicons/react/24/outline';
import {RouteLoader} from './components/RouteLoader';
import {SampleModeBanner} from './components/SampleModeBanner';
import {LemonShell} from './layout/LemonShell';
import {
  apiGet,
  apiPostStream,
  leaveSample,
  listWorkspaceCompanies,
  removeSampleEntries,
} from './lib/api';
import {
  buildFilingPeriodOptions,
  getCurrentReturnPeriod,
  isValidReturnPeriod,
} from './lib/constants';
import {routeUploadedFile} from './lib/fileRouter';
import type {
  AgentTraceStep,
  FounderAssistResponse,
  FounderInboxResponse,
  HelperId,
  MoneyTab,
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
const AskLemonLanding = lazy(() =>
  import('./pages/AskLemonLanding').then((m) => ({default: m.AskLemonLanding})),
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

interface AppProps {
  colorMode: 'light' | 'dark';
  onChangeColorMode: (mode: 'light' | 'dark') => void;
}

const NAV_DESTINATIONS: NavDestination[] = ['ask', 'todo', 'money', 'setup'];
const MONEY_TABS: MoneyTab[] = ['this_month', 'filing', 'helpers'];
const SETUP_SECTIONS: SetupSection[] = ['business', 'connections', 'ca', 'preferences'];

function readLemonUrlState(): {
  nav: NavDestination;
  moneyTab: MoneyTab;
  setupSection: SetupSection;
} {
  if (typeof window === 'undefined') {
    return {nav: 'ask', moneyTab: 'this_month', setupSection: 'business'};
  }
  const params = new URLSearchParams(window.location.search);
  const hashParts = window.location.hash.replace(/^#\/?/, '').split('/');
  const navRaw = params.get('nav') || hashParts[0] || 'ask';
  const nav = (NAV_DESTINATIONS as string[]).includes(navRaw)
    ? (navRaw as NavDestination)
    : 'ask';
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
  if (nav !== 'ask') {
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
    getCurrentReturnPeriod(),
  );
  const [bootError, setBootError] = useState<string | null>(null);
  const [isBootLoading, setIsBootLoading] = useState(true);

  const [turns, setTurns] = useState<AskTurn[]>([]);
  const chatHydratedRef = useRef(false);
  const periodTouchedRef = useRef(false);
  const hasLoadedRef = useRef(false);
  const initialLoadStartedRef = useRef(false);
  const [isBusy, setIsBusy] = useState(false);
  const [isLeavingSample, setIsLeavingSample] = useState(false);
  const [isRemovingSampleEntries, setIsRemovingSampleEntries] = useState(false);
  const [salesSeed, setSalesSeed] = useState<SalesPairSeed | null>(null);

  const refreshState = useCallback(async () => {
    if (!hasLoadedRef.current) {
      setIsBootLoading(true);
      setBootError(null);
    }
    const [inboxRes, wsRes, compRes] = await Promise.all([
      apiGet<FounderInboxResponse>('/api/v1/founder/inbox'),
      apiGet<WorkspaceStateResponse>('/api/v1/workspace/state'),
      listWorkspaceCompanies(),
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
    hasLoadedRef.current = true;
    setBootError(null);
    setIsBootLoading(false);
    if (!chatHydratedRef.current) {
      setTurns(
        wsRes.data.chat_messages.map((m) => ({
          id: m.msg_id,
          role: m.role,
          content: m.content,
          caDetails:
            m.citations && m.citations.length > 0
              ? m.citations.map((c) => `${c.label}: ${c.value} (${c.source})`).join(' | ')
              : undefined,
        })),
      );
      chatHydratedRef.current = true;
    }
    if (!periodTouchedRef.current) {
      const savedPeriod = wsRes.data.available_return_periods?.[0];
      if (wsRes.data.seeded && savedPeriod && isValidReturnPeriod(savedPeriod)) {
        setActiveReturnPeriod(savedPeriod);
      } else {
        setActiveReturnPeriod((prev) =>
          isValidReturnPeriod(prev) ? prev : getCurrentReturnPeriod(),
        );
      }
    }
  }, [showToast]);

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
          body: 'Gmail inbox connected cleanly. You can sync bills or add another inbox.',
          type: 'info',
          uniqueID: 'gmail-oauth-return',
        });
      }
      window.history.replaceState({}, '', window.location.pathname);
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

  async function handleAsk(question: string) {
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
    setActiveNav('ask');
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

  async function handleDropFiles(files: File[]) {
    if (!inbox || files.length === 0) {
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
      } else if (outcome.kind === 'unsupported') {
        setTurns((prev) => [
          ...prev,
          {
            id: `a-file-${Date.now()}-${file.name}`,
            role: 'assistant',
            content: `${outcome.title} — ${outcome.message}`,
          },
        ]);
      } else {
        const safeEndState =
          outcome.kind === 'bill' && outcome.bill
            ? outcome.bill.safe_end_state
            : outcome.status === 'success'
              ? 'auto_verified'
              : outcome.status === 'warning'
                ? 'needs_review'
                : 'hard_integrity_block';
        setTurns((prev) => [
          ...prev,
          {
            id: `a-file-${Date.now()}-${file.name}`,
            role: 'assistant',
            content: `${outcome.title}. ${outcome.message}`,
            cardType: 'file_result',
            cardData: {
              status: outcome.status,
              title: outcome.title,
              message: outcome.message,
              safe_end_state: safeEndState,
            },
            caDetails: outcome.caDetails,
          },
        ]);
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
    setActiveReturnPeriod(getCurrentReturnPeriod());
    await refreshState();
    showToast({body: message, type: 'info', uniqueID: 'company-switch-ok'});
  }

  async function handleWorkspaceReplaced() {
    chatHydratedRef.current = false;
    periodTouchedRef.current = false;
    setTurns([]);
    setActiveReturnPeriod(getCurrentReturnPeriod());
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
    setActiveReturnPeriod(getCurrentReturnPeriod());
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
          onFinished={() => {
            setTurns([]);
            chatHydratedRef.current = false;
            periodTouchedRef.current = false;
            setActiveNav('ask');
            void refreshState();
          }}
          onSeededSample={() => {
            setTurns([]);
            chatHydratedRef.current = false;
            periodTouchedRef.current = false;
            setActiveNav('ask');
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
          <SampleModeBanner
            isSampleCompany={isSampleMode}
            sampleEntriesCount={workspace.sample_entries_count ?? 0}
            isLeavingSample={isLeavingSample}
            isRemovingSampleEntries={isRemovingSampleEntries}
            onLeaveSample={() => void handleLeaveSample()}
            onRemoveSampleEntries={() => void handleRemoveSampleEntries()}
          />
        }
        onSelectNav={(dest) => setActiveNav(dest)}>
        <Suspense fallback={<RouteLoader label="Opening view…" />}>
          {activeNav === 'ask' &&
          (turns.length === 0 ? (
            <AskLemonLanding
              brandName={inbox.brand_profile.brand_name}
              pendingCount={inbox.snapshot.pending_count}
              isBusy={isBusy}
              onAsk={(q) => void handleAsk(q)}
              onDropFiles={(files) => void handleDropFiles(files)}
              onOpenTodo={() => setActiveNav('todo')}
              onOpenFiling={() => {
                setMoneyTab('filing');
                setActiveNav('money');
              }}
            />
          ) : (
            <AskLemonPage
              profile={inbox.brand_profile}
              isSampleMode={workspace.seeded}
              activeReturnPeriod={activeReturnPeriod}
              onChangeReturnPeriod={handleChangeReturnPeriod}
              turns={turns}
              isBusy={isBusy}
              onAsk={(q) => void handleAsk(q)}
              onDropFiles={(files) => void handleDropFiles(files)}
              onClearLocalChat={() => setTurns([])}
              onJumpToNav={(dest) => setActiveNav(dest)}
              onOpenFiling={() => {
                setMoneyTab('filing');
                setActiveNav('money');
              }}
              onOpenHelper={(helper) => {
                setMoneyTab('helpers');
                setActiveHelper(helper);
                setActiveNav('money');
              }}
            />
          ))}

        {activeNav === 'todo' && (
          <TodoInboxPage
            inbox={inbox}
            onMutated={refreshState}
            onJumpToMoneyTab={(tab, helper) => {
              setMoneyTab(tab);
              setActiveHelper(helper ?? null);
              setActiveNav('money');
            }}
            onJumpToNav={(dest) => setActiveNav(dest)}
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
            onJumpToNav={(dest) => setActiveNav(dest)}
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
            onChangeSection={setSetupSection}
            onChangeColorMode={onChangeColorMode}
            onChangeReturnPeriod={handleChangeReturnPeriod}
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
              setSetupSection('business');
              setActiveNav('setup');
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
    </>
  );
}
