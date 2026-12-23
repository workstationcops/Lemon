import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Switch} from '@astryxdesign/core/Switch';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {useClipboard} from '@astryxdesign/core/hooks';
import {apiGet, apiPost} from '../lib/api';
import {LAUNCH_CATEGORIES, PRODUCT_MAKING_OPTIONS} from '../lib/launchOptions';
import type {
  BrandProfile,
  BrowserPlaybookSummary,
  BrowserSessionState,
} from '../lib/types';

interface BrowserCopilotPanelProps {
  profile: BrandProfile;
  returnPeriod?: string;
}

export function BrowserCopilotPanel({profile, returnPeriod}: BrowserCopilotPanelProps) {
  const showToast = useToast();
  const clipboard = useClipboard();
  const [playbooks, setPlaybooks] = useState<BrowserPlaybookSummary[]>([]);
  const [liveReady, setLiveReady] = useState(false);
  const [portalType, setPortalType] = useState('udyam_msme');
  const [customUrl, setCustomUrl] = useState('');
  const [category, setCategory] = useState('');
  const [activityModel, setActivityModel] = useState('');
  const [liveBrowser, setLiveBrowser] = useState(false);
  const [session, setSession] = useState<BrowserSessionState | null>(null);
  const [helperQ, setHelperQ] = useState('');
  const [helperAnswer, setHelperAnswer] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const [startedWithLive, setStartedWithLive] = useState(false);
  const [copiedFieldKey, setCopiedFieldKey] = useState('');
  const copyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    void (async () => {
      const res = await apiGet<{
        playbooks?: BrowserPlaybookSummary[];
        runtime?: {live_browser_ready?: boolean};
      }>('/api/v1/browser/playbooks');
      if (res.ok && res.data.playbooks) {
        setPlaybooks(res.data.playbooks);
        setLiveReady(Boolean(res.data.runtime?.live_browser_ready));
      }
    })();
  }, []);

  useEffect(() => {
    return () => {
      if (copyTimerRef.current !== null) {
        clearTimeout(copyTimerRef.current);
      }
    };
  }, []);

  async function startSession() {
    setIsBusy(true);
    const payload: Record<string, unknown> = {
      portal_type: portalType,
      live_browser: liveBrowser,
      brand_name: profile.brand_name,
      brand_gstin: profile.brand_gstin,
      entity_type: profile.entity_type,
      state_code: profile.brand_state,
      custom_url: portalType === 'custom_website' ? customUrl : '',
    };
    if ((portalType === 'udyam_msme' || portalType === 'trademark_search') && category) {
      payload.category = category;
    }
    if (portalType === 'udyam_msme' && activityModel) {
      payload.activity_model = activityModel;
    }
    if (returnPeriod) {
      payload.return_period = returnPeriod;
    }
    const res = await apiPost<BrowserSessionState>(
      '/api/v1/browser/sessions/start',
      payload,
    );
    setIsBusy(false);
    if (!res.data.session_id) {
      showToast({
        body: res.error || 'Could not start the website guide.',
        type: 'error',
        uniqueID: 'brw-start-err',
      });
      return;
    }
    setSession(res.data);
    setStartedWithLive(liveBrowser);
    setHelperAnswer('');
  }

  async function advanceStep(confirmedGate: boolean) {
    if (!session) {
      return;
    }
    setIsBusy(true);
    const res = await apiPost<BrowserSessionState>(
      `/api/v1/browser/sessions/${encodeURIComponent(session.session_id)}/advance`,
      {human_gate_confirmed: confirmedGate},
    );
    setIsBusy(false);
    if (res.data.session_id) {
      setSession(res.data);
      return;
    }
    showToast({
      body: res.error || 'Could not open the next step. Please try again.',
      type: 'error',
      uniqueID: 'brw-step-err',
    });
  }

  async function askStepHelper() {
    if (!session || !helperQ.trim()) {
      return;
    }
    const res = await apiPost<{answer?: string}>(
      `/api/v1/browser/sessions/${encodeURIComponent(session.session_id)}/ask-helper`,
      {question: helperQ.trim()},
    );
    if (res.data.answer) {
      setHelperAnswer(res.data.answer);
      setHelperQ('');
      return;
    }
    showToast({
      body: res.error || 'Lemon has no answer for this step yet. Please try again.',
      type: 'error',
      uniqueID: 'brw-ask-err',
    });
  }

  async function closeSession() {
    if (!session) {
      return;
    }
    await apiPost(`/api/v1/browser/sessions/${encodeURIComponent(session.session_id)}/close`, {});
    setSession(null);
    setStartedWithLive(false);
  }

  function startAnotherGuide() {
    setSession(null);
    setStartedWithLive(false);
    setHelperAnswer('');
    setHelperQ('');
  }

  function copyFieldValue(fieldKey: string, value: string) {
    void clipboard.copy(value);
    setCopiedFieldKey(fieldKey);
    if (copyTimerRef.current !== null) {
      clearTimeout(copyTimerRef.current);
    }
    copyTimerRef.current = setTimeout(() => setCopiedFieldKey(''), 2000);
  }

  const activeStep =
    session && session.steps[session.current_step_index]
      ? session.steps[session.current_step_index]
      : null;

  const openingStep =
    session &&
    session.current_step_index === 1 &&
    session.session_status !== 'preflight_blocked' &&
    session.session_status !== 'completed'
      ? session.steps[0]
      : null;

  const statusLabel =
    session?.session_status === 'completed'
      ? 'All done'
      : session?.session_status === 'preflight_blocked'
        ? 'Blocked'
        : session?.waiting_for_human_gate
          ? 'Needs you'
          : 'In progress';

  return (
    <VStack gap={4}>
      <Text color="secondary">
        Step-by-step help on official websites. You always type passwords, OTPs and picture codes yourself.
      </Text>

      {!session && (
        <VStack gap={4}>
          <Selector
            label="Which website do you need help with?"
            options={
              playbooks.length > 0
                ? playbooks.map((p) => ({
                    value: p.portal_type,
                    label: p.title,
                    description: p.portal_host,
                  }))
                : [
                    {
                      value: 'udyam_msme',
                      label: 'Free Udyam registration',
                      description: 'udyamregistration.gov.in',
                    },
                    {
                      value: 'gst_reg01',
                      label: 'GST registration',
                      description: 'reg.gst.gov.in',
                    },
                    {
                      value: 'trademark_search',
                      label: 'Trademark search',
                      description: 'tmrsearch.ipindia.gov.in',
                    },
                    {
                      value: 'gst_gstr2b_download',
                      label: 'Download your GST credit file',
                      description: 'services.gst.gov.in',
                    },
                    {
                      value: 'custom_website',
                      label: 'Another website',
                      description: 'Any public https:// site',
                    },
                  ]
            }
            value={portalType}
            onChange={(val) => val && setPortalType(val)}
          />

          {portalType === 'custom_website' && (
            <TextInput
              label="Website URL (https://)"
              placeholder="https://services.gst.gov.in"
              value={customUrl}
              onChange={setCustomUrl}
            />
          )}

          {(portalType === 'udyam_msme' || portalType === 'trademark_search') && (
            <Selector
              label="What does your brand sell?"
              options={LAUNCH_CATEGORIES}
              value={category}
              placeholder="Select…"
              isOptional
              onChange={(val) => val && setCategory(val)}
            />
          )}

          {portalType === 'udyam_msme' && (
            <Selector
              label="How are your products made?"
              options={PRODUCT_MAKING_OPTIONS}
              value={activityModel}
              placeholder="Select…"
              isOptional
              onChange={(val) => val && setActivityModel(val)}
            />
          )}

          {liveReady && (
            <Switch
              label="Let Lemon open the website and type your details"
              description="You watch every step. You log in, type OTPs and submit yourself."
              value={liveBrowser}
              onChange={setLiveBrowser}
            />
          )}

          <Button
            label="Start guided steps"
            variant="primary"
            isLoading={isBusy}
            onClick={() => void startSession()}
          />
        </VStack>
      )}

      {session && (
        <VStack gap={4}>
          <HStack hAlign="between" vAlign="center" gap={2} wrap="wrap">
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={
                  session.session_status === 'completed'
                    ? 'success'
                    : session.waiting_for_human_gate ||
                        session.session_status === 'preflight_blocked'
                      ? 'warning'
                      : 'accent'
                }
                label={statusLabel}
              />
              <Text weight="semibold">{session.portal_title}</Text>
            </HStack>
            <Button label="End guide" variant="ghost" size="sm" onClick={() => void closeSession()} />
          </HStack>

          {session.session_status === 'preflight_blocked' && (
            <VStack gap={3}>
              <Text color="secondary">{session.plain_english_summary}</Text>
              <HStack>
                <Button
                  label="Start another guide"
                  variant="secondary"
                  onClick={startAnotherGuide}
                />
              </HStack>
            </VStack>
          )}

          {session.session_status === 'completed' && (
            <VStack gap={3}>
              <Banner
                status="success"
                collapsible={false}
                title="All done"
                description={session.plain_english_summary}
              />
              <HStack>
                <Button
                  label="Start another guide"
                  variant="primary"
                  onClick={startAnotherGuide}
                />
              </HStack>
            </VStack>
          )}

          {session.session_status !== 'preflight_blocked' &&
            session.session_status !== 'completed' &&
            (openingStep || (startedWithLive && !session.live_browser_active)) && (
              <VStack gap={4}>
                {openingStep && (
                  <VStack gap={1}>
                    <Text weight="medium">{openingStep.title}</Text>
                    <Text>{openingStep.plain_english_instruction}</Text>
                    {openingStep.dead_end_tip && (
                      <Text type="supporting" color="secondary">
                        Tip: {openingStep.dead_end_tip}
                      </Text>
                    )}
                  </VStack>
                )}
                {startedWithLive && !session.live_browser_active && (
                  <Banner
                    status="info"
                    collapsible={false}
                    title="Lemon could not open a browser window"
                    description="Open the website yourself and follow the steps here."
                  />
                )}
              </VStack>
            )}

          {activeStep &&
            session.session_status !== 'completed' &&
            session.session_status !== 'preflight_blocked' && (
              <Card padding={4}>
                <VStack gap={3}>
                  <Text type="supporting" color="secondary">
                    Step {activeStep.step_index} of {session.total_steps - 1}
                  </Text>
                  <Heading level={4}>{activeStep.title}</Heading>
                  <Text>{activeStep.plain_english_instruction}</Text>

                  {activeStep.step_id !== 'g2b_upload_gate' && activeStep.portal_url && (
                    <HStack gap={2} wrap="wrap">
                      <Button
                        label="Open the website"
                        variant="secondary"
                        href={activeStep.portal_url}
                        target="_blank"
                        rel="noopener noreferrer"
                      />
                    </HStack>
                  )}

                  {activeStep.kind === 'human_gate' && (
                    <Banner
                      status="warning"
                      collapsible={false}
                      title="Your turn"
                      description={activeStep.human_gate_reason}
                    />
                  )}

                  {activeStep.fields_to_fill.length > 0 && (
                    <VStack gap={2}>
                      <Text type="supporting" weight="medium">
                        Copy these details
                      </Text>
                      {activeStep.fields_to_fill.map((f) => (
                        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2} key={f.field_key}>
                          <VStack gap={1}>
                            <Text type="supporting" color="secondary">
                              {f.label}
                            </Text>
                            {f.value ? (
                              <Text>{f.value}</Text>
                            ) : (
                              <Text type="supporting" color="secondary">
                                Type yours
                              </Text>
                            )}
                          </VStack>
                          {f.value && (
                            <Button
                              label={copiedFieldKey === f.field_key ? 'Copied' : 'Copy'}
                              variant="secondary"
                              size="sm"
                              onClick={() => copyFieldValue(f.field_key, f.value)}
                            />
                          )}
                        </HStack>
                      ))}
                    </VStack>
                  )}

                  <HStack gap={2} wrap="wrap">
                    <Button
                      label={
                        session.waiting_for_human_gate
                          ? 'I completed this step'
                          : 'Next step'
                      }
                      variant="primary"
                      isLoading={isBusy}
                      onClick={() => void advanceStep(session.waiting_for_human_gate)}
                    />
                  </HStack>

                  {activeStep.dead_end_tip && (
                    <Text type="supporting" color="secondary">
                      Tip: {activeStep.dead_end_tip}
                    </Text>
                  )}
                </VStack>
              </Card>
            )}

          <Divider />
          <VStack gap={2}>
            <TextInput
              label="Stuck on this page? Ask a quick question"
              placeholder="e.g. Which NIC code do I choose?"
              value={helperQ}
              onChange={setHelperQ}
              onEnter={() => void askStepHelper()}
            />
            <HStack hAlign="end">
              <Button
                label="Ask helper"
                variant="secondary"
                size="sm"
                onClick={() => void askStepHelper()}
              />
            </HStack>
            {helperAnswer && <Text>{helperAnswer}</Text>}
          </VStack>
        </VStack>
      )}
    </VStack>
  );
}
