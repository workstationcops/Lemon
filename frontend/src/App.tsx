import {useCallback, useEffect, useState} from 'react';
import {Center} from '@astryxdesign/core/Center';
import {Spinner} from '@astryxdesign/core/Spinner';
import {VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {SalesPairDialog, type SalesPairSeed} from './components/SalesPairDialog';
import {SampleModeBanner} from './components/SampleModeBanner';
import {WelcomeWizard} from './components/WelcomeWizard';
import {LemonShell} from './layout/LemonShell';
import {apiGet, apiPost, apiPostStream} from './lib/api';
import {routeUploadedFile} from './lib/fileRouter';
import type {
  AgentTraceStep,
  FounderAssistResponse,
  FounderInboxResponse,
  HelperId,
  MoneyTab,
  NavDestination,
  SetupSection,
  WorkspaceStateResponse,
} from './lib/types';
import {AskLemonLanding} from './pages/AskLemonLanding';
import {AskLemonPage, type AskTurn} from './pages/AskLemonPage';
import {MoneyAndTaxPage} from './pages/MoneyAndTaxPage';
import {SetupPage} from './pages/SetupPage';
import {TodoInboxPage} from './pages/TodoInboxPage';

interface AppProps {
  colorMode: 'light' | 'dark';
  onChangeColorMode: (mode: 'light' | 'dark') => void;
}

export function App({colorMode, onChangeColorMode}: AppProps) {
  const showToast = useToast();
  const [inbox, setInbox] = useState<FounderInboxResponse | null>(null);
  const [workspace, setWorkspace] = useState<WorkspaceStateResponse | null>(null);
  const [activeNav, setActiveNav] = useState<NavDestination>('ask');
  const [moneyTab, setMoneyTab] = useState<MoneyTab>('this_month');
  const [activeHelper, setActiveHelper] = useState<HelperId | null>(null);
  const [setupSection, setSetupSection] = useState<SetupSection>('business');

  const [turns, setTurns] = useState<AskTurn[]>([]);
  const [chatHydrated, setChatHydrated] = useState(false);
  const [isBusy, setIsBusy] = useState(false);
  const [isResetting, setIsResetting] = useState(false);
  const [salesSeed, setSalesSeed] = useState<SalesPairSeed | null>(null);

  const refreshState = useCallback(async () => {
    const [inboxRes, wsRes] = await Promise.all([
      apiGet<FounderInboxResponse>('/api/v1/founder/inbox'),
      apiGet<WorkspaceStateResponse>('/api/v1/workspace/state'),
    ]);
    if (inboxRes.ok) {
      setInbox(inboxRes.data);
    }
    if (wsRes.ok) {
      setWorkspace(wsRes.data);
      if (!chatHydrated && wsRes.data.chat_messages.length > 0) {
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
        setChatHydrated(true);
      } else if (!chatHydrated) {
        setChatHydrated(true);
      }
    }
  }, [chatHydrated]);

  useEffect(() => {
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

    const mergeStep = (prevSteps: AgentTraceStep[] = [], incoming: AgentTraceStep): AgentTraceStep[] => {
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
              t.id === asstId
                ? {...t, traceSteps: mergeStep(t.traceSteps, step)}
                : t,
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
        setTurns((prev) => [
          ...prev,
          {
            id: `a-file-${Date.now()}-${file.name}`,
            role: 'assistant',
            content: `${outcome.title}. ${outcome.message}`,
            cardType: 'file_result',
            cardData: {status: outcome.status, title: outcome.title},
            caDetails: outcome.caDetails,
          },
        ]);
      }
    }
    setIsBusy(false);
    await refreshState();
  }

  async function handleResetToRealBusiness() {
    setIsResetting(true);
    await apiPost('/api/v1/workspace/reset', {});
    setTurns([]);
    setChatHydrated(false);
    setIsResetting(false);
    showToast({
      body: 'Cleared sample data. Let us set up your real business.',
      type: 'info',
      uniqueID: 'reset-real-ok',
    });
    await refreshState();
  }

  if (!inbox || !workspace) {
    return (
      <Center height="100dvh">
        <VStack gap={3} hAlign="center">
          <Spinner size="md" />
          <Text color="secondary">Opening Lemon…</Text>
        </VStack>
      </Center>
    );
  }

  if (inbox.needs_onboarding) {
    return (
      <WelcomeWizard
        initialProfile={inbox.brand_profile}
        onFinished={() => {
          setTurns([]);
          setActiveNav('ask');
          void refreshState();
        }}
        onSeededSample={() => {
          setTurns([]);
          setActiveNav('ask');
          void refreshState();
        }}
      />
    );
  }

  const isSampleMode =
    workspace.seeded &&
    workspace.brand_profile.brand_name === 'Lemon Apparel Studio Pvt. Ltd.';

  return (
    <>
      <LemonShell
        activeNav={activeNav}
        pendingCount={inbox.snapshot.pending_count}
        profile={inbox.brand_profile}
        banner={
          <SampleModeBanner
            isVisible={isSampleMode}
            isResetting={isResetting}
            onResetToRealBusiness={() => void handleResetToRealBusiness()}
          />
        }
        onSelectNav={(dest) => setActiveNav(dest)}
        onOpenBrandSetup={() => {
          setSetupSection('business');
          setActiveNav('setup');
        }}>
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
              latestReturnPeriod={workspace.latest_gstr2b_recon?.return_period}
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
            onChangeSection={setSetupSection}
            onChangeColorMode={onChangeColorMode}
            onMutated={refreshState}
          />
        )}
      </LemonShell>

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
    </>
  );
}
