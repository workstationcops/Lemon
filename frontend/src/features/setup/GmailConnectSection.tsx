import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {DateInput} from '@astryxdesign/core/DateInput';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import type {ISODateString} from '@astryxdesign/core/utils';
import {StatusText} from '../../components/StatusText';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiDelete, apiGet, apiPost} from '../../lib/api';
import {formatInr} from '../../lib/constants';
import {billsFirst, gmailOutcome} from '../../lib/gmailItems';
import {
  buildMailSyncPayload,
  defaultMailPeriodSelection,
  gstQuarterOptions,
  mailPresetOptions,
  recentMonthOptions,
  type MailPeriodPreset,
  type MailPeriodSelection,
} from '../../lib/mailPeriods';
import type {
  BrandProfile,
  GmailAccountInfo,
  GmailConnectionStatus,
  IMAPStatusResponse,
} from '../../lib/types';
import {GmailSignIn} from './GmailSignIn';

interface GmailSyncItemPreview {
  bill_id?: string;
  filename?: string;
  vendor_name?: string;
  invoice_no?: string;
  status?: string;
  total_amount?: string;
  plain_english_note?: string;
}

type FeedbackStatus = 'info' | 'warning' | 'error' | 'success';

interface FeedbackState {
  status: FeedbackStatus;
  title: string;
  description: string;
}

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
  const imapHostSyncedRef = useRef(false);
  const presetOptions = mailPresetOptions();
  const monthOptions = recentMonthOptions();
  const quarterOptions = gstQuarterOptions().map((q) => ({value: q.key, label: q.label}));
  const [gmailPeriod, setGmailPeriod] = useState<MailPeriodSelection>(() =>
    defaultMailPeriodSelection(),
  );
  const [searchKeyword, setSearchKeyword] = useState('');
  const [syncSummary, setSyncSummary] = useState('');
  const [syncedItems, setSyncedItems] = useState<GmailSyncItemPreview[]>([]);
  const [gmailError, setGmailError] = useState<FeedbackState | null>(null);
  const [technicalNotes, setTechnicalNotes] = useState('');
  const [isBusy, setIsBusy] = useState(false);

  const [imapHost, setImapHost] = useState('imap.gmail.com');
  const [imapEmail, setImapEmail] = useState('');
  const [imapPassword, setImapPassword] = useState('');
  const [imapPeriod, setImapPeriod] = useState<MailPeriodSelection>(() =>
    defaultMailPeriodSelection(),
  );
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
    if (!imapStatus || imapHostSyncedRef.current) {
      return;
    }
    imapHostSyncedRef.current = true;
    if (IMAP_SERVER_OPTIONS.some((opt) => opt.value === imapStatus.host)) {
      setImapHost(imapStatus.host);
    }
  }, [imapStatus]);

  async function handleConnected(emailAddress: string) {
    setGmailError(null);
    showToast({
      body: `${emailAddress || 'Your Gmail inbox'} is connected. You can add another one.`,
      type: 'info',
      uniqueID: `gmail-connected-${emailAddress}`,
    });
    await refreshStatus();
  }

  async function disconnectAccount(accountId: string) {
    setIsBusy(true);
    const res = await apiDelete<{plain_english_message?: string}>(
      `/api/v1/gmail/accounts/${encodeURIComponent(accountId)}`,
    );
    setIsBusy(false);
    if (res.ok) {
      setGmailError(null);
      showToast({
        body: plainOr(res.data.plain_english_message, 'Disconnected Gmail inbox.'),
        type: 'info',
        uniqueID: `gmail-del-${accountId}`,
      });
    } else {
      setGmailError({
        status: 'error',
        title: 'Could not disconnect this inbox',
        description: plainOr(res.data.plain_english_message || res.error, 'Try again.'),
      });
    }
    await refreshStatus();
  }

  async function runSync(demoMode: boolean) {
    const built = demoMode
      ? {payload: {days_back: 30}}
      : buildMailSyncPayload(gmailPeriod);
    if (built.error) {
      setGmailError({
        status: 'warning',
        title: 'Check your date range',
        description: built.error,
      });
      return;
    }
    setIsBusy(true);
    setGmailError(null);
    setSyncSummary('');
    const res = await apiPost<{
      plain_english_summary?: string;
      items?: GmailSyncItemPreview[];
    }>('/api/v1/gmail/sync', {
      ...built.payload,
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
      setGmailError({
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
    const built = buildMailSyncPayload(imapPeriod);
    if (built.error) {
      setImapFeedback({
        status: 'warning',
        title: 'Check your date range',
        description: built.error,
      });
      return;
    }
    setIsBusy(true);
    setImapFeedback(null);
    setSyncSummary('');
    const hasTypedCreds = Boolean(imapEmail.trim() || imapPassword.trim());
    const res = await apiPost<{
      plain_english_summary?: string;
      items?: GmailSyncItemPreview[];
    }>('/api/v1/gmail/imap/sync', {
      ...built.payload,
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

  const accounts = (status?.connected_accounts ?? []).filter(
    (acc) => !acc.connected_account_id.startsWith('imap-'),
  );
  const signedOut = status?.needs_sign_in ?? [];
  const hasInbox = accounts.length > 0;

  const imapDetails = [
    imapStatus?.plain_english_status ?? '',
    ...(imapStatus?.setup_steps ?? []).map((step, idx) => `${idx + 1}. ${step}`),
    'The connection is read-only and encrypted (TLS, port 993).',
  ]
    .filter(Boolean)
    .join(' ');
  function inboxRow(acc: GmailAccountInfo, isSignedOut: boolean) {
    return (
      <ListItem
        key={acc.connected_account_id}
        label={acc.email_address || 'Gmail inbox'}
        description={isSignedOut ? 'Signed out. Press Add another Gmail to sign in again.' : undefined}
        endContent={
          <Button
            label={isSignedOut ? 'Remove' : 'Disconnect'}
            variant="ghost"
            size="sm"
            isDisabled={isBusy}
            onClick={() => void disconnectAccount(acc.connected_account_id)}
          />
        }
      />
    );
  }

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
            variant={
              status?.connected
                ? 'success'
                : status?.mode === 'composio_unreachable'
                  ? 'warning'
                  : 'neutral'
            }
            label={
              status === null
                ? 'Checking…'
                : status.connected
                  ? status.connected_accounts_count > 1
                    ? `${status.connected_accounts_count} connected`
                    : 'Connected'
                  : status.mode === 'composio_unreachable'
                    ? 'Temporarily offline'
                    : 'Not connected'
            }
          />
        </HStack>

        {status?.mode === 'composio_unreachable' && (
          <Banner
            status="warning"
            collapsible={false}
            title="Could not reach Composio right now"
            description="Your Composio sign-in is still saved on this computer. Check your internet and try again."
          />
        )}

        {gmailError && (
          <Banner
            status={gmailError.status}
            collapsible={false}
            title={gmailError.title}
            description={gmailError.description}
          />
        )}

        {(hasInbox || signedOut.length > 0) && (
          <List density="compact" hasDividers>
            {accounts.map((acc) => inboxRow(acc, false))}
            {signedOut.map((acc) => inboxRow(acc, true))}
          </List>
        )}

        {hasInbox && !profile.brand_gstin.trim() && (
          <Banner
            status="info"
            collapsible={false}
            title="Add your GST number"
            description={GST_NUMBER_HINT}
          />
        )}

        {hasInbox && (
          <VStack gap={2}>
            <HStack gap={2} vAlign="end" wrap="wrap">
              <Selector
                label="Period"
                options={presetOptions}
                value={gmailPeriod.preset}
                onChange={(v) =>
                  v && setGmailPeriod((prev) => ({...prev, preset: v as MailPeriodPreset}))
                }
              />
              {gmailPeriod.preset === 'month' && (
                <Selector
                  label="Month"
                  options={monthOptions}
                  value={gmailPeriod.specificMonth}
                  onChange={(v) =>
                    v && setGmailPeriod((prev) => ({...prev, specificMonth: v}))
                  }
                />
              )}
              {gmailPeriod.preset === 'quarter' && (
                <Selector
                  label="Quarter"
                  options={quarterOptions}
                  value={gmailPeriod.quarterKey}
                  onChange={(v) =>
                    v && setGmailPeriod((prev) => ({...prev, quarterKey: v}))
                  }
                />
              )}
              {gmailPeriod.preset === 'custom' && (
                <>
                  <DateInput
                    label="From"
                    value={(gmailPeriod.dateFrom || undefined) as ISODateString | undefined}
                    onChange={(v) =>
                      setGmailPeriod((prev) => ({...prev, dateFrom: v ?? ''}))
                    }
                  />
                  <DateInput
                    label="To"
                    value={(gmailPeriod.dateTo || undefined) as ISODateString | undefined}
                    onChange={(v) =>
                      setGmailPeriod((prev) => ({...prev, dateTo: v ?? ''}))
                    }
                  />
                </>
              )}
              <TextInput
                label="Supplier or word"
                isOptional
                placeholder="e.g. Amazon, Shiprocket"
                value={searchKeyword}
                onChange={setSearchKeyword}
                width={220}
              />
              <Button
                label="Bring in bills"
                variant="primary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void runSync(false)}
              />
            </HStack>
            <Text type="supporting" color="secondary">
              You can also pull bills for any month, quarter, or date range directly from Ask Lemon
              chat.
            </Text>
          </VStack>
        )}

        <HStack gap={2} vAlign="start" wrap="wrap">
          <GmailSignIn hasInbox={hasInbox} isDisabled={isBusy} onConnected={handleConnected} />
          {status?.mode === 'composio_unreachable' && (
            <Button
              label="Check again"
              variant="secondary"
              size="sm"
              isDisabled={isBusy}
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

        <Text type="supporting" color="secondary">
          The sign-in runs through Composio, an outside service that can read the emails Lemon asks
          for. Google asks for wider access than Lemon needs. Lemon only reads, and never deletes or
          marks an email.
        </Text>

        <Collapsible
          defaultIsOpen={false}
          trigger={
            <Text type="supporting" color="secondary" weight="medium">
              Use Zoho, Outlook or an app password instead
            </Text>
          }>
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
                label="Period"
                options={presetOptions}
                value={imapPeriod.preset}
                onChange={(v) =>
                  v && setImapPeriod((prev) => ({...prev, preset: v as MailPeriodPreset}))
                }
              />
              {imapPeriod.preset === 'month' && (
                <Selector
                  label="Month"
                  options={monthOptions}
                  value={imapPeriod.specificMonth}
                  onChange={(v) =>
                    v && setImapPeriod((prev) => ({...prev, specificMonth: v}))
                  }
                />
              )}
              {imapPeriod.preset === 'quarter' && (
                <Selector
                  label="Quarter"
                  options={quarterOptions}
                  value={imapPeriod.quarterKey}
                  onChange={(v) =>
                    v && setImapPeriod((prev) => ({...prev, quarterKey: v}))
                  }
                />
              )}
              {imapPeriod.preset === 'custom' && (
                <>
                  <DateInput
                    label="From"
                    value={(imapPeriod.dateFrom || undefined) as ISODateString | undefined}
                    onChange={(v) =>
                      setImapPeriod((prev) => ({...prev, dateFrom: v ?? ''}))
                    }
                  />
                  <DateInput
                    label="To"
                    value={(imapPeriod.dateTo || undefined) as ISODateString | undefined}
                    onChange={(v) =>
                      setImapPeriod((prev) => ({...prev, dateTo: v ?? ''}))
                    }
                  />
                </>
              )}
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
        </Collapsible>

        {syncSummary && <Text type="supporting">{syncSummary}</Text>}

        {syncedItems.length > 0 && (
          <List density="compact" hasDividers>
            {billsFirst(syncedItems).slice(0, 20).map((item, idx) => (
              <ListItem
                key={`${item.bill_id || item.filename || 'att'}-${idx}`}
                label={item.vendor_name || item.filename || 'Invoice attachment'}
                description={
                  item.status === 'imported'
                    ? `${item.invoice_no ? `${item.invoice_no} · ` : ''}${item.filename || ''}`
                    : item.plain_english_note || item.filename || ''
                }
                endContent={
                  item.status === 'imported' ? (
                    <Text weight="medium">{formatInr(item.total_amount)}</Text>
                  ) : (
                    <Text type="supporting" color="secondary">
                      {gmailOutcome(item.status)}
                    </Text>
                  )
                }
              />
            ))}
          </List>
        )}

        <CADetailsDisclosure
          details={[
            status?.plain_english_status ?? '',
            imapDetails,
            technicalNotes,
          ]
            .filter(Boolean)
            .join(' ')}
        />
      </VStack>
    </Card>
  );
}
