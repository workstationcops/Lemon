import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {StatusText} from '../../components/StatusText';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiDelete, apiGet, apiPost} from '../../lib/api';
import {formatInr} from '../../lib/constants';
import type {BrandProfile, GmailConnectionStatus, IMAPStatusResponse} from '../../lib/types';

interface GmailSyncItemPreview {
  bill_id?: string;
  filename?: string;
  vendor_name?: string;
  invoice_no?: string;
  status?: string;
  total_amount?: string;
  plain_english_note?: string;
}

type EmailSetupTab = 'imap' | 'composio';
type FeedbackStatus = 'info' | 'warning' | 'error' | 'success';

interface FeedbackState {
  status: FeedbackStatus;
  title: string;
  description: string;
}

const WINDOW_OPTIONS = [
  {value: '30', label: 'Last 30 days'},
  {value: '90', label: 'Last 90 days'},
  {value: '365', label: 'Last 1 year'},
];

const IMAP_SERVER_OPTIONS = [
  {value: 'imap.gmail.com', label: 'Gmail'},
  {value: 'imap.zoho.in', label: 'Zoho Mail (India)'},
  {value: 'imap.zoho.com', label: 'Zoho Mail (Global)'},
  {value: 'outlook.office365.com', label: 'Outlook / Microsoft 365'},
  {value: 'imap.fastmail.com', label: 'Fastmail'},
];

/** Server messages can carry mail protocol words or setting names; the page must not. */
function plainOr(text: string | undefined, fallback: string): string {
  const isTechnical =
    /\b(imaps?|tls|body\.peek)\b|port 993/i.test(text || '') ||
    /\b[A-Z]{2,}_[A-Z0-9_]+\b/.test(text || '');
  return text && !isTechnical ? text : fallback;
}

const GST_NUMBER_HINT =
  'Your GST number is not saved in Setup, under Your Business. Until then Lemon matches bills by company name.';

interface GmailConnectSectionProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  onSynced: () => Promise<void>;
}

export function GmailConnectSection({profile, isSampleMode, onSynced}: GmailConnectSectionProps) {
  const showToast = useToast();
  const [status, setStatus] = useState<GmailConnectionStatus | null>(null);
  const [imapStatus, setImapStatus] = useState<IMAPStatusResponse | null>(null);
  const [activeTab, setActiveTab] = useState<EmailSetupTab>('imap');
  const tabInitializedRef = useRef(false);
  const imapHostSyncedRef = useRef(false);
  const [alias, setAlias] = useState('Work Gmail');
  const [daysBack, setDaysBack] = useState('30');
  const [searchKeyword, setSearchKeyword] = useState('');
  const [syncSummary, setSyncSummary] = useState('');
  const [syncedItems, setSyncedItems] = useState<GmailSyncItemPreview[]>([]);
  const [composioError, setComposioError] = useState<FeedbackState | null>(null);
  const [technicalNotes, setTechnicalNotes] = useState('');
  const [isBusy, setIsBusy] = useState(false);

  const [imapHost, setImapHost] = useState('imap.gmail.com');
  const [imapEmail, setImapEmail] = useState('');
  const [imapPassword, setImapPassword] = useState('');
  const [imapDaysBack, setImapDaysBack] = useState('30');
  const [imapKeyword, setImapKeyword] = useState('');
  const [imapFeedback, setImapFeedback] = useState<FeedbackState | null>(null);

  async function refreshStatus() {
    const [gmailRes, imapRes] = await Promise.all([
      apiGet<GmailConnectionStatus>('/api/v1/gmail/status'),
      apiGet<IMAPStatusResponse>('/api/v1/gmail/imap/status'),
    ]);
    if (gmailRes.ok) {
      setStatus(gmailRes.data);
    }
    if (imapRes.ok) {
      setImapStatus(imapRes.data);
    }
  }

  useEffect(() => {
    void refreshStatus();
    const onFocus = () => {
      void refreshStatus();
    };
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, []);

  useEffect(() => {
    if (!status || tabInitializedRef.current) {
      return;
    }
    tabInitializedRef.current = true;
    setActiveTab(status.provider === 'imap' || !status.configured ? 'imap' : 'composio');
  }, [status]);

  useEffect(() => {
    if (!imapStatus || imapHostSyncedRef.current) {
      return;
    }
    imapHostSyncedRef.current = true;
    if (IMAP_SERVER_OPTIONS.some((opt) => opt.value === imapStatus.host)) {
      setImapHost(imapStatus.host);
    }
  }, [imapStatus]);

  useEffect(() => {
    const accounts = status?.connected_accounts ?? [];
    if (accounts.length === 0) {
      return;
    }
    const taken = new Set(
      accounts.map((a) => (a.alias || '').trim().toLowerCase()).filter(Boolean),
    );
    const currentClean = alias.trim().replace(/[^A-Za-z0-9_-]+/g, '-').toLowerCase();
    if (taken.has(currentClean) || alias.trim() === 'Work Gmail') {
      const candidates = [
        'Accounts Gmail',
        'Founder Gmail',
        `Gmail Inbox ${accounts.length + 1}`,
        `Gmail Inbox ${accounts.length + 2}`,
      ];
      const next = candidates.find(
        (c) => !taken.has(c.replace(/[^A-Za-z0-9_-]+/g, '-').toLowerCase()),
      );
      if (next && next !== alias) {
        setAlias(next);
      }
    }
  }, [status?.connected_accounts]);

  async function connectGmail() {
    setIsBusy(true);
    setComposioError(null);
    const res = await apiPost<{redirect_url?: string; plain_english_message?: string}>(
      '/api/v1/gmail/connect',
      {
        alias: alias.trim() || 'Primary Gmail',
        callback_url: `${window.location.origin}/?gmail_connected=1`,
      },
    );
    setIsBusy(false);
    if (res.data.redirect_url) {
      window.open(res.data.redirect_url, '_blank', 'noopener,noreferrer');
      showToast({
        body: 'Opened Google sign-in in a new tab. Choose any Gmail account — you can connect multiple inboxes.',
        type: 'info',
        uniqueID: 'gmail-oauth',
      });
    } else {
      const raw = res.data.plain_english_message || res.error;
      const msg = plainOr(
        raw,
        'Could not open Google sign-in. Check the one-time setup and try again.',
      );
      setTechnicalNotes(raw || '');
      setComposioError({
        status: 'error',
        title: 'Could not open Gmail sign-in',
        description: msg,
      });
      showToast({
        body: msg,
        type: 'error',
        uniqueID: 'gmail-setup-msg',
      });
    }
    await refreshStatus();
  }

  async function disconnectAccount(accountId: string) {
    setIsBusy(true);
    const res = await apiDelete<{plain_english_message?: string}>(
      `/api/v1/gmail/accounts/${encodeURIComponent(accountId)}`,
    );
    setIsBusy(false);
    if (res.ok) {
      setComposioError(null);
      showToast({
        body: plainOr(res.data.plain_english_message, 'Disconnected Gmail inbox.'),
        type: 'info',
        uniqueID: `gmail-del-${accountId}`,
      });
    } else {
      setComposioError({
        status: 'error',
        title: 'Could not disconnect this inbox',
        description: plainOr(res.data.plain_english_message || res.error, 'Try again.'),
      });
    }
    await refreshStatus();
  }

  async function runSync(demoMode: boolean) {
    setIsBusy(true);
    setComposioError(null);
    setSyncSummary('');
    const res = await apiPost<{
      plain_english_summary?: string;
      items?: GmailSyncItemPreview[];
    }>('/api/v1/gmail/sync', {
      days_back: Number(daysBack) || 30,
      max_emails: 15,
      custom_query: demoMode ? '' : searchKeyword.trim(),
      demo_mode: demoMode,
      provider: demoMode ? 'auto' : 'composio',
      save_to_workspace: true,
      brand_state: profile.brand_state,
      brand_gstin: profile.brand_gstin,
    });
    setIsBusy(false);
    const items = Array.isArray(res.data.items) ? res.data.items : [];
    const raw = res.data.plain_english_summary || res.error;
    setTechnicalNotes(raw || '');
    setSyncedItems(items);
    if (res.safeEndState === 'hard_integrity_block' || (!res.ok && items.length === 0)) {
      setComposioError({
        status: 'error',
        title: 'Could not fetch bills',
        description: plainOr(raw, 'Check that your inbox is still connected and try again.'),
      });
    } else {
      setSyncSummary(plainOr(raw, 'Finished looking for bills.'));
    }
    await refreshStatus();
    await onSynced();
  }

  async function testImapConnection() {
    setIsBusy(true);
    setImapFeedback(null);
    const hasTypedCreds = Boolean(imapEmail.trim() || imapPassword.trim());
    const res = await apiPost<{
      connected?: boolean;
      plain_english_message?: string;
    }>(
      '/api/v1/gmail/imap/test',
      hasTypedCreds
        ? {
            email_address: imapEmail.trim(),
            app_password: imapPassword,
            host: imapHost,
            port: 993,
            folder: imapStatus?.folder || 'INBOX',
          }
        : {},
    );
    setIsBusy(false);
    const connected = res.ok && Boolean(res.data.connected);
    const raw = res.data.plain_english_message || res.error;
    const message = plainOr(
      raw,
      connected
        ? 'Lemon can read this inbox.'
        : 'Could not connect. Check the email address and app password, then try again.',
    );
    setTechnicalNotes(raw || '');
    setImapFeedback({
      status: connected ? 'success' : 'error',
      title: connected ? 'Email connected' : 'Could not connect',
      description: message,
    });
    showToast({
      body: message,
      type: connected ? 'info' : 'error',
      uniqueID: 'gmail-imap-test',
    });
    await refreshStatus();
  }

  async function runImapSync() {
    setIsBusy(true);
    setImapFeedback(null);
    setSyncSummary('');
    const hasTypedCreds = Boolean(imapEmail.trim() || imapPassword.trim());
    const res = await apiPost<{
      plain_english_summary?: string;
      items?: GmailSyncItemPreview[];
    }>('/api/v1/gmail/imap/sync', {
      days_back: Number(imapDaysBack) || 30,
      max_emails: 15,
      custom_query: imapKeyword.trim(),
      save_to_workspace: true,
      brand_state: profile.brand_state,
      brand_gstin: profile.brand_gstin,
      ...(hasTypedCreds
        ? {
            email_address: imapEmail.trim(),
            app_password: imapPassword,
            host: imapHost,
            port: 993,
            folder: imapStatus?.folder || 'INBOX',
          }
        : {}),
    });
    setIsBusy(false);
    const items = Array.isArray(res.data.items) ? res.data.items : [];
    const raw = res.data.plain_english_summary || res.error;
    const isFailed =
      res.safeEndState === 'hard_integrity_block' || (!res.ok && items.length === 0);
    setTechnicalNotes(raw || '');
    setSyncedItems(items);
    setImapFeedback({
      status: isFailed ? 'error' : res.ok ? 'success' : 'warning',
      title: isFailed
        ? 'Could not fetch bills'
        : res.ok
          ? 'Finished looking for bills'
          : 'Some bills need your review',
      description: plainOr(
        raw,
        isFailed
          ? 'Check the email address and app password, then try again.'
          : 'Check To-Do for anything that needs you.',
      ),
    });
    if (res.ok) {
      setImapPassword('');
    }
    await refreshStatus();
    await onSynced();
  }

  const composioConfigured = Boolean(
    status?.available_providers
      ? status.available_providers.includes('composio')
      : status?.configured && status.provider !== 'imap',
  );
  const composioAccounts = (status?.connected_accounts ?? []).filter(
    (acc) => !acc.connected_account_id.startsWith('imap-'),
  );
  const composioConnected = composioConfigured && composioAccounts.length > 0;

  const imapDetails = [
    imapStatus?.plain_english_status ?? '',
    ...(imapStatus?.setup_steps ?? []).map((step, idx) => `${idx + 1}. ${step}`),
    'The connection is read-only and encrypted (TLS, port 993).',
  ]
    .filter(Boolean)
    .join(' ');
  const composioSetupDetails = (status?.setup_steps ?? [])
    .map((step, idx) => `${idx + 1}. ${step}`)
    .join(' ');

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Bills from your email</Heading>
            <Text type="supporting" color="secondary">
              Lemon brings PDF and photo bills from your inbox and skips the ones you already have.
            </Text>
          </VStack>
          <StatusText
            variant={status?.connected ? 'success' : 'neutral'}
            label={
              status?.connected
                ? status.connected_accounts_count > 1
                  ? `${status.connected_accounts_count} connected`
                  : 'Connected'
                : 'Not connected'
            }
          />
        </HStack>

        <TabList
          hasDivider
          value={activeTab}
          onChange={(v) => setActiveTab(v as EmailSetupTab)}>
          <Tab value="imap" label="App password (private)" />
          <Tab value="composio" label="Google sign-in (via Composio)" />
        </TabList>

        {activeTab === 'imap' && (
          <VStack gap={3}>
            <Banner
              status="info"
              collapsible={false}
              title="Straight from this computer to your inbox"
              description="Lemon only reads your emails and never deletes or marks them as read. No outside service is involved. The app password you type here is not saved."
            />

            {imapStatus?.configured && (
              <Text type="supporting" color="secondary">
                Email set up on this computer: {imapStatus.email_address}
              </Text>
            )}

            {imapFeedback && (
              <Banner
                status={imapFeedback.status}
                collapsible={false}
                title={imapFeedback.title}
                description={imapFeedback.description}
              />
            )}

            {imapStatus?.configured && !profile.brand_gstin.trim() && (
              <Banner
                status="info"
                collapsible={false}
                title="Add your GST number"
                description={GST_NUMBER_HINT}
              />
            )}

            <HStack gap={2} vAlign="end" wrap="wrap">
              <Selector
                label="Mail server"
                options={IMAP_SERVER_OPTIONS}
                value={imapHost}
                onChange={(v) => v && setImapHost(v)}
              />
              <TextInput
                type="email"
                label="Email address"
                isOptional={Boolean(imapStatus?.configured)}
                placeholder="accounts@yourbrand.in"
                value={imapEmail}
                onChange={setImapEmail}
                width={240}
              />
              <TextInput
                type="password"
                autoComplete="off"
                label="App password"
                description="16 characters, made in your email account's security settings."
                isOptional={Boolean(imapStatus?.configured)}
                placeholder="xxxx xxxx xxxx xxxx"
                value={imapPassword}
                onChange={setImapPassword}
                width={240}
              />
            </HStack>

            <HStack gap={2} vAlign="end" wrap="wrap">
              <Selector
                label="Search window"
                options={WINDOW_OPTIONS}
                value={imapDaysBack}
                onChange={(v) => v && setImapDaysBack(v)}
              />
              <TextInput
                label="Vendor or keyword"
                isOptional
                placeholder="e.g. Amazon, Shiprocket"
                value={imapKeyword}
                onChange={setImapKeyword}
                width={220}
              />
              <Button
                label="Test connection"
                variant="secondary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void testImapConnection()}
              />
              <Button
                label="Fetch bills directly"
                variant="primary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void runImapSync()}
              />
            </HStack>

          </VStack>
        )}

        {activeTab === 'composio' && (
          <VStack gap={3}>
            <Text type="supporting" color="secondary">
              Composio is an outside service. It can read the emails Lemon asks for.
            </Text>

            {composioError && (
              <Banner
                status={composioError.status}
                collapsible={false}
                title={composioError.title}
                description={composioError.description}
              />
            )}

            {composioAccounts.length > 0 && (
              <List density="compact" hasDividers>
                {composioAccounts.map((acc) => (
                  <ListItem
                    key={acc.connected_account_id}
                    label={acc.email_address || acc.alias || 'Gmail inbox'}
                    description={acc.email_address && acc.alias ? acc.alias : 'Connected Gmail inbox'}
                    endContent={
                      <Button
                        label="Disconnect"
                        variant="ghost"
                        size="sm"
                        onClick={() => void disconnectAccount(acc.connected_account_id)}
                      />
                    }
                  />
                ))}
              </List>
            )}

            {status && !composioConfigured && (
              <Banner
                status="info"
                collapsible={false}
                title="One-time setup needed to connect real Gmail"
                description="Google sign-in is not set up on this computer yet. The steps are under Details for your CA below. Until then, drop bill PDFs or photos into Ask Lemon or Money & Tax."
              />
            )}

            {composioConnected && !profile.brand_gstin.trim() && (
              <Banner
                status="info"
                collapsible={false}
                title="Add your GST number"
                description={GST_NUMBER_HINT}
              />
            )}

            {composioConfigured && composioConnected && (
              <HStack gap={2} vAlign="end" wrap="wrap">
                <Selector
                  label="Search window"
                  options={WINDOW_OPTIONS}
                  value={daysBack}
                  onChange={(v) => v && setDaysBack(v)}
                />
                <TextInput
                  label="Vendor or keyword"
                  isOptional
                  placeholder="e.g. Amazon, Shiprocket"
                  value={searchKeyword}
                  onChange={setSearchKeyword}
                  width={220}
                />
                <Button
                  label="Sync bills now"
                  variant="primary"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void runSync(false)}
                />
              </HStack>
            )}

            <HStack gap={2} vAlign="end" wrap="wrap">
              {composioConfigured ? (
                <>
                  <TextInput
                    label="Inbox label"
                    value={alias}
                    onChange={setAlias}
                    width={220}
                  />
                  <Button
                    label={composioConnected ? 'Add another Gmail inbox' : 'Connect Gmail (1-Click)'}
                    variant="secondary"
                    size="sm"
                    isLoading={isBusy}
                    onClick={() => void connectGmail()}
                  />
                </>
              ) : (
                <Button
                  label="Refresh status"
                  variant="secondary"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void refreshStatus()}
                />
              )}
              {isSampleMode && (
                <Button
                  label="Preview sample inbox sync"
                  variant="ghost"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void runSync(true)}
                />
              )}
            </HStack>
          </VStack>
        )}

        {syncSummary && <Text type="supporting">{syncSummary}</Text>}

        {syncedItems.length > 0 && (
          <List density="compact" hasDividers>
            {syncedItems.slice(0, 6).map((item, idx) => (
              <ListItem
                key={`${item.bill_id || item.filename || 'att'}-${idx}`}
                label={item.vendor_name || item.filename || 'Invoice attachment'}
                description={
                  item.status === 'imported'
                    ? `${item.invoice_no ? `${item.invoice_no} · ` : ''}${item.filename || ''}`
                    : item.plain_english_note || item.filename || ''
                }
                endContent={
                  item.total_amount && item.total_amount !== '0.00' ? (
                    <Text weight="medium">{formatInr(item.total_amount)}</Text>
                  ) : (
                    <Text type="supporting" color="secondary">
                      {item.status === 'skipped_duplicate' ? 'Already saved' : 'Left out'}
                    </Text>
                  )
                }
              />
            ))}
          </List>
        )}

        <CADetailsDisclosure
          details={[
            activeTab === 'imap'
              ? imapDetails
              : status && !composioConfigured
                ? composioSetupDetails
                : (status?.plain_english_status ?? ''),
            technicalNotes,
          ]
            .filter(Boolean)
            .join(' ')}
        />
      </VStack>
    </Card>
  );
}
