import {useCallback, useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {List, ListItem} from '@astryxdesign/core/List';
import {ProgressBar} from '@astryxdesign/core/ProgressBar';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Switch} from '@astryxdesign/core/Switch';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {
  checkAIKey,
  deleteGeminiKey,
  getAIStatus,
  saveGeminiKey,
  updateAISettings,
} from '../../lib/api';
import {AppDialog} from '../../components/AppDialog';
import {ScanReaderKey} from './ScanReaderKey';
import {StatusText} from '../../components/StatusText';
import {formatInr} from '../../lib/constants';
import type {AIStatusResponse} from '../../lib/types';

interface FeedbackState {
  status: 'info' | 'warning' | 'error' | 'success';
  title: string;
  description: string;
}

function parseAmount(raw: string): number {
  const value = Number.parseFloat(raw);
  return Number.isFinite(value) && value > 0 ? value : 0;
}

export function AISection() {
  const showToast = useToast();
  const [status, setStatus] = useState<AIStatusResponse | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [isBusy, setIsBusy] = useState(false);
  const [keyDraft, setKeyDraft] = useState('');
  const [budgetDraft, setBudgetDraft] = useState('');
  const [feedback, setFeedback] = useState<FeedbackState | null>(null);
  const [keyCheck, setKeyCheck] = useState<FeedbackState | null>(null);
  const [consentOpen, setConsentOpen] = useState(false);

  const refreshStatus = useCallback(async () => {
    const res = await getAIStatus();
    if (res.ok) {
      setStatus(res.data);
      setBudgetDraft(res.data.monthly_budget_inr);
    } else {
      setFeedback({
        status: 'error',
        title: 'Could not load AI settings',
        description: res.error || 'Could not read the current AI settings.',
      });
    }
    setIsLoading(false);
  }, []);

  useEffect(() => {
    void refreshStatus();
    const onFocus = () => {
      void refreshStatus();
    };
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [refreshStatus]);

  function showFeedback(next: FeedbackState, toastId: string) {
    setFeedback(next);
    showToast({
      body: next.description,
      type: next.status === 'error' ? 'error' : 'info',
      uniqueID: toastId,
    });
  }

  async function handleSaveKey() {
    const value = keyDraft.trim();
    if (!value) {
      showFeedback(
        {
          status: 'warning',
          title: 'Enter your Gemini key first',
          description: 'Paste your Gemini key in the box, then click Save key.',
        },
        'ai-key-empty',
      );
      return;
    }
    setIsBusy(true);
    const res = await saveGeminiKey(value);
    setIsBusy(false);
    if (!res.ok) {
      showFeedback(
        {
          status: 'error',
          title: 'Could not save the key',
          description: res.error || 'Lemon could not save your Gemini key.',
        },
        'ai-key-save-err',
      );
      return;
    }
    setKeyDraft('');
    setKeyCheck(null);
    showFeedback(
      {
        status: 'success',
        title: 'Gemini key saved',
        description:
          'Your key is saved securely. Use the switch above to turn AI on when you are ready.',
      },
      'ai-key-saved',
    );
    await refreshStatus();
  }

  async function handleRemoveKey() {
    setIsBusy(true);
    const res = await deleteGeminiKey();
    setIsBusy(false);
    if (!res.ok) {
      showFeedback(
        {
          status: 'error',
          title: 'Could not remove the key',
          description: res.error || 'Lemon could not remove your Gemini key.',
        },
        'ai-key-del-err',
      );
      return;
    }
    setKeyDraft('');
    setKeyCheck(null);
    showFeedback(
      {
        status: 'info',
        title: 'Gemini key removed',
        description: 'AI is now off. Lemon works fully by hand until you add a key and switch it on.',
      },
      'ai-key-removed',
    );
    await refreshStatus();
  }

  async function handleCheckKey() {
    setIsBusy(true);
    const res = await checkAIKey();
    setIsBusy(false);
    if (!res.ok) {
      setKeyCheck({
        status: 'error',
        title: 'Key check could not run',
        description: res.error || 'Lemon could not check your Gemini key right now.',
      });
      return;
    }
    setKeyCheck({
      status: res.data.ok ? 'success' : 'error',
      title: res.data.ok ? 'Key works' : 'Key check needs attention',
      description: res.data.message,
    });
  }

  async function applySettings(
    payload: {enabled?: boolean; consent?: boolean; monthly_budget_inr?: string},
    successMessage: string,
    toastId: string,
  ): Promise<boolean> {
    setIsBusy(true);
    const res = await updateAISettings(payload);
    setIsBusy(false);
    if (!res.ok) {
      showFeedback(
        {
          status: 'error',
          title: 'Could not save that AI setting',
          description: res.error || 'Please check that value and try again.',
        },
        `${toastId}-err`,
      );
      return false;
    }
    setStatus(res.data);
    setBudgetDraft(res.data.monthly_budget_inr);
    showFeedback(
      {status: 'success', title: 'AI setting saved', description: successMessage},
      toastId,
    );
    return true;
  }

  async function handleToggle(nextEnabled: boolean) {
    if (!status || isBusy) {
      return;
    }
    if (!nextEnabled) {
      await applySettings(
        {enabled: false},
        'AI is off. Lemon works fully by hand.',
        'ai-off',
      );
      return;
    }
    if (!status.key_saved) {
      showFeedback(
        {
          status: 'warning',
          title: 'Save your Gemini key first',
          description: 'Add your Gemini key below, then switch AI on.',
        },
        'ai-need-key',
      );
      return;
    }
    if (!status.consent_given) {
      setConsentOpen(true);
      return;
    }
    await applySettings({enabled: true}, 'AI is on.', 'ai-on');
  }

  async function handleConfirmConsent() {
    const ok = await applySettings(
      {enabled: true, consent: true},
      'AI is on. You can switch it off at any time.',
      'ai-consent-on',
    );
    if (ok) {
      setConsentOpen(false);
    }
  }

  async function handleSaveBudget() {
    const raw = budgetDraft.trim();
    if (!raw) {
      showFeedback(
        {
          status: 'warning',
          title: 'Enter a monthly budget',
          description: 'Enter the monthly AI budget in rupees, for example 1000.',
        },
        'ai-budget-empty',
      );
      return;
    }
    await applySettings(
      {monthly_budget_inr: raw},
      `Monthly AI budget saved as ${formatInr(raw)}.`,
      'ai-budget-saved',
    );
  }

  if (!status) {
    return (
      <Card padding={4} variant="muted">
        <VStack gap={3}>
          <Heading level={4}>AI Assistant</Heading>
          {feedback ? (
            <Banner
              status={feedback.status}
              collapsible={false}
              title={feedback.title}
              description={feedback.description}
            />
          ) : (
            <Text type="supporting" color="secondary">
              {isLoading ? 'Checking AI settings…' : 'AI settings are ready to load.'}
            </Text>
          )}
          <HStack>
            <Button
              label="Load AI settings"
              variant="secondary"
              size="sm"
              isLoading={isLoading}
              onClick={() => void refreshStatus()}
            />
          </HStack>
        </VStack>
      </Card>
    );
  }

  const spentValue = parseAmount(status.spent_this_month_inr);
  const budgetValue = parseAmount(status.monthly_budget_inr);
  const barMax = budgetValue > 0 ? budgetValue : 1;
  const barValue = Math.min(spentValue, barMax);
  const switchLockedByKey = !status.key_saved && !status.enabled;
  const switchDisabled = isBusy || status.managed_by_environment || switchLockedByKey;
  const switchDescription = status.managed_by_environment
    ? "This computer's start-up settings manage AI on or off, so it is locked here."
    : !status.key_saved
      ? 'Save your Gemini key below first, then switch AI on.'
      : 'When AI is on, Lemon can read bills and answer chat questions with Google Gemini.';
  const statusLabel = status.paused
    ? 'Paused'
    : status.enabled
      ? 'AI is on'
      : 'AI is off';

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>AI Assistant</Heading>
            <Text type="supporting" color="secondary">
              Choose whether Lemon may use Google Gemini to read bills, answer questions, and
              check tax details. Everything still works by hand when AI is off.
            </Text>
          </VStack>
          <StatusText
            variant={status.paused ? 'warning' : status.enabled ? 'success' : 'neutral'}
            label={statusLabel}
          />
        </HStack>

        {feedback && (
          <Banner
            status={feedback.status}
            collapsible={false}
            title={feedback.title}
            description={feedback.description}
          />
        )}

        {!status.enabled && (
          <Banner
            status="info"
            collapsible={false}
            title={
              status.consent_outdated
                ? 'AI is off until you agree again'
                : 'AI is off: Lemon works fully by hand'
            }
            description={
              status.consent_outdated
                ? 'The list of what Lemon sends to Google has changed. Switch AI on below to read the new list.'
                : 'No bills, questions, or book summaries are sent to Google while AI is off.'
            }
          />
        )}

        {status.paused && (
          <Banner
            status="warning"
            collapsible={false}
            title="AI is paused this month"
            description={status.pause_reason}
          />
        )}

        {status.managed_by_environment && (
          <Banner
            status="info"
            collapsible={false}
            title="AI is managed by this computer's start-up settings"
            description="The on/off choice is locked by this computer's start-up settings. You can still manage your key below."
          />
        )}

        <Switch
          label="Use Google Gemini for AI help"
          description={switchDescription}
          value={status.enabled}
          onChange={(checked) => void handleToggle(checked)}
          isDisabled={switchDisabled}
          disabledMessage={
            status.managed_by_environment
              ? "This computer's start-up settings manage AI on or off, so it is locked here."
              : 'Save your Gemini key below first, then switch AI on.'
          }
          isLoading={isBusy}
        />

        <Divider />

        <VStack gap={2}>
          <Heading level={4}>Gemini key</Heading>
          {status.key_saved ? (
            <HStack gap={2} vAlign="center" wrap="wrap">
              <StatusDot variant="success" label="Key saved" />
              <Text type="supporting" color="secondary">
                Saved key: {status.key_preview} (never shown in full again)
              </Text>
            </HStack>
          ) : (
            <Text type="supporting" color="secondary">
              No Gemini key is saved yet. Save one to switch AI on.
            </Text>
          )}
          <HStack gap={2} vAlign="end" wrap="wrap">
            <TextInput
              type="password"
              autoComplete="off"
              label={status.key_saved ? 'Replace Gemini key' : 'Gemini API key'}
              placeholder={
                status.key_saved
                  ? 'Paste a new key to replace the saved one'
                  : 'Paste your Gemini key'
              }
              value={keyDraft}
              onChange={setKeyDraft}
              width={320}
            />
            <Button
              label={status.key_saved ? 'Replace key' : 'Save key'}
              variant="primary"
              size="sm"
              isLoading={isBusy}
              isDisabled={!keyDraft.trim()}
              onClick={() => void handleSaveKey()}
            />
            <Button
              label="Check key"
              variant="secondary"
              size="sm"
              isLoading={isBusy}
              onClick={() => void handleCheckKey()}
            />
            {status.key_saved && (
              <Button
                label="Remove key"
                variant="destructive"
                size="sm"
                isLoading={isBusy}
                onClick={() => void handleRemoveKey()}
              />
            )}
          </HStack>
          {keyCheck && (
            <Banner
              status={keyCheck.status}
              collapsible={false}
              title={keyCheck.title}
              description={keyCheck.description}
            />
          )}
        </VStack>

        <Divider />

        <ScanReaderKey isSaved={status.datalab_key_saved} onChanged={refreshStatus} />

        <Divider />

        <VStack gap={2}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <Heading level={4}>Monthly AI budget</Heading>
            <Text type="supporting" color="secondary">
              Model: {status.model_label}
            </Text>
          </HStack>
          <Text type="supporting" color="secondary">
            {status.month_label}: {formatInr(status.spent_this_month_inr)} spent of{' '}
            {formatInr(status.monthly_budget_inr)} ({status.calls_this_month} AI calls).{' '}
            {formatInr(status.remaining_inr)} left this month.
          </Text>
          <ProgressBar
            label={`${status.month_label} AI spending`}
            value={barValue}
            max={barMax}
            hasValueLabel
            variant={status.paused ? 'warning' : 'accent'}
            formatValueLabel={() =>
              `${formatInr(status.spent_this_month_inr)} of ${formatInr(status.monthly_budget_inr)}`
            }
          />
          <HStack gap={2} vAlign="end" wrap="wrap">
            <TextInput
              label="Monthly budget (₹)"
              placeholder="1000.00"
              value={budgetDraft}
              onChange={setBudgetDraft}
              width={200}
            />
            <Button
              label="Save budget"
              variant="secondary"
              size="sm"
              isLoading={isBusy}
              onClick={() => void handleSaveBudget()}
            />
          </HStack>
          {status.consent_given && status.consent_at && (
            <Text type="supporting" color="secondary">
              Privacy consent given on {status.consent_at}.
            </Text>
          )}
        </VStack>

        <AppDialog
          title="Before AI is switched on"
          subtitle="Please read what Lemon sends to Google, and what it never sends."
          isOpen={consentOpen}
          onClose={() => {
            if (!isBusy) {
              setConsentOpen(false);
            }
          }}
          width={560}
          purpose="form">
          <List density="compact" hasDividers edge="flush">
            {status.what_is_sent.map((sentence, index) => (
              <ListItem
                key={index}
                label={<Text type="supporting">{sentence}</Text>}
              />
            ))}
          </List>
          <HStack gap={2} vAlign="center" wrap="wrap">
            <Button
              label="Agree & switch on"
              variant="primary"
              size="sm"
              isLoading={isBusy}
              onClick={() => void handleConfirmConsent()}
            />
            <Button
              label="Not now"
              variant="secondary"
              size="sm"
              isDisabled={isBusy}
              onClick={() => setConsentOpen(false)}
            />
          </HStack>
        </AppDialog>
      </VStack>
    </Card>
  );
}
