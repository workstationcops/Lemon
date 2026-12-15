import {useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiDelete, apiGet, apiPost} from '../../lib/api';
import {formatInr} from '../../lib/constants';
import type {BrandProfile, GmailConnectionStatus} from '../../lib/types';

interface GmailSyncItemPreview {
  bill_id?: string;
  filename?: string;
  vendor_name?: string;
  invoice_no?: string;
  status?: string;
  total_amount?: string;
  plain_english_note?: string;
}

const WINDOW_OPTIONS = [
  {value: '30', label: 'Last 30 days'},
  {value: '90', label: 'Last 90 days'},
  {value: '365', label: 'Last 1 year'},
];

interface GmailConnectSectionProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  onSynced: () => Promise<void>;
}

export function GmailConnectSection({profile, isSampleMode, onSynced}: GmailConnectSectionProps) {
  const showToast = useToast();
  const [status, setStatus] = useState<GmailConnectionStatus | null>(null);
  const [alias, setAlias] = useState('Work Gmail');
  const [daysBack, setDaysBack] = useState('30');
  const [searchKeyword, setSearchKeyword] = useState('');
  const [syncSummary, setSyncSummary] = useState('');
  const [syncedItems, setSyncedItems] = useState<GmailSyncItemPreview[]>([]);
  const [connectError, setConnectError] = useState('');
  const [isBusy, setIsBusy] = useState(false);

  async function refreshStatus() {
    const res = await apiGet<GmailConnectionStatus>('/api/v1/gmail/status');
    if (res.ok) {
      setStatus(res.data);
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
    setConnectError('');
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
      const msg =
        res.data.plain_english_message ||
        res.error ||
        'Could not create a Gmail sign-in link right now.';
      setConnectError(msg);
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
    showToast({
      body: res.data.plain_english_message || 'Disconnected Gmail inbox.',
      type: 'info',
      uniqueID: `gmail-del-${accountId}`,
    });
    await refreshStatus();
  }

  async function runSync(demoMode: boolean) {
    setIsBusy(true);
    const res = await apiPost<{
      plain_english_summary?: string;
      items?: GmailSyncItemPreview[];
    }>('/api/v1/gmail/sync', {
      days_back: Number(daysBack) || 30,
      max_emails: 15,
      custom_query: demoMode ? '' : searchKeyword.trim(),
      demo_mode: demoMode,
      save_to_workspace: true,
      brand_state: profile.brand_state,
      brand_gstin: profile.brand_gstin,
    });
    setIsBusy(false);
    setSyncSummary(res.data.plain_english_summary || 'Gmail sync completed.');
    setSyncedItems(Array.isArray(res.data.items) ? res.data.items : []);
    await refreshStatus();
    await onSynced();
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Gmail Bills Auto-Import</Heading>
            <Text type="supporting" color="secondary">
              Pull PDF and image bills straight from your inbox and block duplicates automatically.
            </Text>
          </VStack>
          <StatusDot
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

        {connectError && (
          <Banner
            status="error"
            collapsible={false}
            title="Could not open Gmail sign-in"
            description={connectError}
          />
        )}

        {status?.connected_accounts && status.connected_accounts.length > 0 && (
          <List density="compact" hasDividers>
            {status.connected_accounts.map((acc) => (
              <ListItem
                key={acc.connected_account_id}
                label={acc.email_address || acc.alias || acc.connected_account_id}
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

        {status && !status.configured && (
          <VStack gap={2}>
            <Banner
              status="info"
              collapsible={false}
              title="One-time setup needed to connect real Gmail"
              description="Add a free COMPOSIO_API_KEY to your local .env file and restart Lemon — then 1-click Google sign-in will pull invoice PDFs automatically. Until then, you can drop bill PDFs or photos right into Ask Lemon or Money & Tax."
            />
            {status.setup_steps && status.setup_steps.length > 0 && (
              <List density="compact" hasDividers>
                {status.setup_steps.map((step, idx) => (
                  <ListItem key={idx} label={`Step ${idx + 1}`} description={step} />
                ))}
              </List>
            )}
          </VStack>
        )}

        {status?.connected && !profile.brand_gstin.trim() && (
          <Banner
            status="info"
            collapsible={false}
            title="Add your GSTIN for strict B2B matching"
            description="Your company GSTIN isn't saved in Setup → Your Business yet. Lemon is matching by company name right now — add your 15-digit GSTIN so only bills carrying your exact GSTIN are imported."
          />
        )}

        {status?.configured && status?.connected && (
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
          {status?.configured ? (
            <>
              <TextInput
                label="Inbox label"
                value={alias}
                onChange={setAlias}
                width={220}
              />
              <Button
                label={status?.connected ? 'Add another Gmail inbox' : 'Connect Gmail (1-Click)'}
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
                      {item.status === 'skipped_duplicate' ? 'Already saved' : 'Skipped'}
                    </Text>
                  )
                }
              />
            ))}
          </List>
        )}

        {status?.plain_english_status && (
          <CADetailsDisclosure details={status.plain_english_status} />
        )}
      </VStack>
    </Card>
  );
}
