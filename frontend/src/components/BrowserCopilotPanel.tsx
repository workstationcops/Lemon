import {useEffect, useState} from 'react';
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
import {CADetailsDisclosure} from './CADetailsDisclosure';
import {apiGet, apiPost} from '../lib/api';
import type {
  BrandProfile,
  BrowserPlaybookSummary,
  BrowserSessionState,
} from '../lib/types';

interface BrowserCopilotPanelProps {
  profile: BrandProfile;
}

export function BrowserCopilotPanel({profile}: BrowserCopilotPanelProps) {
  const showToast = useToast();
  const [playbooks, setPlaybooks] = useState<BrowserPlaybookSummary[]>([]);
  const [liveReady, setLiveReady] = useState(false);
  const [portalType, setPortalType] = useState('udyam_msme');
  const [customUrl, setCustomUrl] = useState('');
  const [liveBrowser, setLiveBrowser] = useState(false);
  const [session, setSession] = useState<BrowserSessionState | null>(null);
  const [helperQ, setHelperQ] = useState('');
  const [helperAnswer, setHelperAnswer] = useState('');
  const [isBusy, setIsBusy] = useState(false);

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

  async function startSession() {
    setIsBusy(true);
    const res = await apiPost<BrowserSessionState>('/api/v1/browser/sessions/start', {
      portal_type: portalType,
      live_browser: liveBrowser,
      brand_name: profile.brand_name,
      brand_gstin: profile.brand_gstin,
      entity_type: profile.entity_type,
      state_code: profile.brand_state,
      custom_url: portalType === 'custom_website' ? customUrl : '',
    });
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
    }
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
    }
  }

  async function closeSession() {
    if (!session) {
      return;
    }
    await apiPost(`/api/v1/browser/sessions/${encodeURIComponent(session.session_id)}/close`, {});
    setSession(null);
  }

  const activeStep =
    session && session.steps[session.current_step_index]
      ? session.steps[session.current_step_index]
      : null;

  return (
    <VStack gap={4}>
      <VStack gap={1}>
        <Heading level={3}>Guided Government Website Helper</Heading>
        <Text color="secondary">
          Step-by-step help on official government websites. Lemon always pauses when it is time
          for you to enter an OTP, password, or CAPTCHA yourself.
        </Text>
      </VStack>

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
                      label: 'Free Udyam MSME Registration',
                      description: 'udyamregistration.gov.in',
                    },
                    {
                      value: 'gst_reg01',
                      label: 'GST Registration (REG-01)',
                      description: 'services.gst.gov.in',
                    },
                    {
                      value: 'trademark_search',
                      label: 'Public Trademark Search',
                      description: 'tmrsearch.ipindia.gov.in',
                    },
                    {
                      value: 'gst_gstr2b_download',
                      label: 'Download GSTR-2B JSON',
                      description: 'gst.gov.in',
                    },
                    {
                      value: 'custom_website',
                      label: 'Another public https:// website',
                      description: 'Any safe public https:// site',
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

          {liveReady && (
            <Switch
              label="Open a visible browser window alongside"
              description="Turn off to follow a calm step-by-step preview first."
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
          <HStack hAlign="between" vAlign="center" gap={2}>
            <HStack gap={2} vAlign="center">
              <StatusDot
                variant={
                  session.session_status === 'completed'
                    ? 'success'
                    : session.waiting_for_human_gate
                      ? 'warning'
                      : 'accent'
                }
                label={session.session_status}
              />
              <Text weight="semibold">{session.portal_title}</Text>
            </HStack>
            <Button label="End guide" variant="ghost" size="sm" onClick={() => void closeSession()} />
          </HStack>

          <Text color="secondary">{session.plain_english_summary}</Text>

          {activeStep && session.session_status !== 'completed' && (
            <Card padding={4}>
              <VStack gap={3}>
                <Text type="supporting" color="secondary">
                  Step {activeStep.step_index + 1} of {session.total_steps}
                </Text>
                <Heading level={4}>{activeStep.title}</Heading>
                <Text>{activeStep.plain_english_instruction}</Text>

                {session.waiting_for_human_gate && (
                  <Banner
                    status="warning"
                    collapsible={false}
                    title="Your turn — Lemon paused for safety"
                    description={
                      session.active_human_gate_reason ||
                      'Please enter the OTP, password, or CAPTCHA directly on the website, then tap below.'
                    }
                  />
                )}

                {activeStep.fields_to_fill.length > 0 && (
                  <VStack gap={1}>
                    <Text type="supporting" weight="medium">
                      Ready to type:
                    </Text>
                    {activeStep.fields_to_fill.map((f) => (
                      <Text key={f.field_key} type="supporting" color="secondary">
                        {f.label}: {f.value}
                      </Text>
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
                  <CADetailsDisclosure details={activeStep.dead_end_tip} />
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
