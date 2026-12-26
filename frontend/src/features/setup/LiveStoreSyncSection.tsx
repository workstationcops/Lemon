import {useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {List, ListItem} from '@astryxdesign/core/List';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {AppDialog} from '../../components/AppDialog';
import {StatusText} from '../../components/StatusText';
import {
  deleteLiveSyncCredentials,
  getLiveSyncStatus,
  saveLiveSyncCredentials,
  syncLiveMonth,
  testLiveSyncProvider,
} from '../../lib/api';
import {formatMonth} from '../../lib/constants';
import type {
  BrandProfile,
  LiveProviderName,
  LiveSyncStatusResponse,
} from '../../lib/types';

interface LiveStoreSyncSectionProps {
  profile: BrandProfile;
  activeReturnPeriod: string;
  onSynced: () => Promise<void>;
}

const PROVIDER_META: Record<
  LiveProviderName,
  {title: string; subtitle: string; dialogTitle: string}
> = {
  shopify: {
    title: 'Shopify',
    subtitle: 'Pull monthly orders & check product GST',
    dialogTitle: 'Connect Shopify',
  },
  razorpay: {
    title: 'Razorpay',
    subtitle: 'Pull payouts & gateway fees automatically',
    dialogTitle: 'Connect Razorpay',
  },
  shiprocket: {
    title: 'Shiprocket',
    subtitle: 'Pull COD remittances & RTO deliveries',
    dialogTitle: 'Connect Shiprocket',
  },
};

export function LiveStoreSyncSection({
  profile,
  activeReturnPeriod,
  onSynced,
}: LiveStoreSyncSectionProps) {
  const showToast = useToast();
  const [status, setStatus] = useState<LiveSyncStatusResponse | null>(null);
  const [activeDialog, setActiveDialog] = useState<LiveProviderName | null>(null);
  const [shopifyAuthMode, setShopifyAuthMode] = useState<'client_credentials' | 'legacy_token'>(
    'client_credentials',
  );
  const [shopDomain, setShopDomain] = useState('');
  const [shopClientId, setShopClientId] = useState('');
  const [shopClientSecret, setShopClientSecret] = useState('');
  const [shopToken, setShopToken] = useState('');
  const [rzpKeyId, setRzpKeyId] = useState('');
  const [rzpKeySecret, setRzpKeySecret] = useState('');
  const [srEmail, setSrEmail] = useState('');
  const [srPassword, setSrPassword] = useState('');
  const [busyAction, setBusyAction] = useState('');
  const [isSyncing, setIsSyncing] = useState(false);
  const [syncNotice, setSyncNotice] = useState<{
    status: 'success' | 'warning' | 'error';
    text: string;
  } | null>(null);

  async function refreshStatus() {
    const res = await getLiveSyncStatus();
    if (res.ok) {
      setStatus(res.data);
      const shop = res.data.providers.find((p) => p.provider === 'shopify');
      if (shop?.account_hint && !shopDomain) {
        setShopDomain(shop.account_hint);
      }
      if (shop?.auth_mode === 'legacy_token') {
        setShopifyAuthMode('legacy_token');
      }
      const sr = res.data.providers.find((p) => p.provider === 'shiprocket');
      if (sr?.account_hint && !srEmail) {
        setSrEmail(sr.account_hint);
      }
    }
  }

  useEffect(() => {
    void refreshStatus();
  }, [profile.brand_id]);

  function providerInfo(provider: LiveProviderName) {
    return status?.providers.find((p) => p.provider === provider);
  }

  async function handleSave(provider: LiveProviderName) {
    setBusyAction('save');
    const payload =
      provider === 'shopify'
        ? shopifyAuthMode === 'client_credentials'
          ? {
              provider,
              shop_domain: shopDomain.trim(),
              client_id: shopClientId.trim(),
              client_secret: shopClientSecret.trim(),
            }
          : {
              provider,
              shop_domain: shopDomain.trim(),
              access_token: shopToken.trim(),
            }
        : provider === 'razorpay'
          ? {provider, key_id: rzpKeyId.trim(), key_secret: rzpKeySecret.trim()}
          : {provider, email: srEmail.trim(), password: srPassword.trim()};

    const res = await saveLiveSyncCredentials(payload);
    setBusyAction('');
    if (!res.ok) {
      showToast({
        body: res.data.error || res.error || `Could not connect ${PROVIDER_META[provider].title}.`,
        type: 'error',
        uniqueID: `live-save-err-${provider}`,
      });
      return;
    }
    if (provider === 'shopify') {
      setShopClientId('');
      setShopClientSecret('');
      setShopToken('');
    } else if (provider === 'razorpay') {
      setRzpKeyId('');
      setRzpKeySecret('');
    } else {
      setSrPassword('');
    }
    if (res.data.sync_status) {
      setStatus(res.data.sync_status);
    } else {
      await refreshStatus();
    }
    showToast({
      body: res.data.login_checked
        ? `${PROVIDER_META[provider].title} connected.`
        : `${PROVIDER_META[provider].title} saved. Lemon could not check the login, because live connections are off.`,
      type: 'info',
      uniqueID: `live-save-ok-${provider}`,
    });
    setActiveDialog(null);
  }

  async function handleTest(provider: LiveProviderName) {
    setBusyAction('test');
    const res = await testLiveSyncProvider(provider);
    setBusyAction('');
    const ok = Boolean(res.ok && res.data.connected);
    showToast({
      body: res.data.plain_english_message || res.error || (ok ? 'Connected.' : 'Test failed.'),
      type: ok ? 'info' : 'error',
      uniqueID: `live-test-${provider}`,
    });
  }

  async function handleDisconnect(provider: LiveProviderName) {
    setBusyAction('disconnect');
    const res = await deleteLiveSyncCredentials(provider);
    setBusyAction('');
    if (res.ok && res.data.sync_status) {
      setStatus(res.data.sync_status);
    } else {
      await refreshStatus();
    }
    showToast({
      body: `${PROVIDER_META[provider].title} disconnected.`,
      type: 'info',
      uniqueID: `live-del-${provider}`,
    });
    setActiveDialog(null);
  }

  async function handleSyncMonth() {
    setIsSyncing(true);
    setSyncNotice(null);
    const res = await syncLiveMonth({
      return_period: activeReturnPeriod,
      seller_state: profile.brand_state,
    });
    setIsSyncing(false);
    const summary =
      res.data.plain_english_summary || res.error || 'Finished checking connected accounts.';
    const nextStatus =
      res.safeEndState === 'auto_verified'
        ? 'success'
        : res.safeEndState === 'hard_integrity_block'
          ? 'error'
          : 'warning';
    setSyncNotice({status: nextStatus, text: summary});
    showToast({
      body: summary,
      type: nextStatus === 'error' ? 'error' : 'info',
      uniqueID: 'live-sync-month',
    });
    await refreshStatus();
    await onSynced();
  }

  const orderedProviders: LiveProviderName[] = ['shopify', 'razorpay', 'shiprocket'];
  const connectedCount = orderedProviders.filter((p) => providerInfo(p)?.connected).length;
  const dialogInfo = activeDialog ? providerInfo(activeDialog) : undefined;

  return (
    <>
      <Card id="live-sync" padding={4} variant="muted">
        <VStack gap={3}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <VStack gap={0.5}>
              <Heading level={4}>Store &amp; Payout Connections</Heading>
              <Text type="supporting" color="secondary">
                Connect once and Lemon brings in the orders and payouts of a month with one click. You
                can also keep adding the files yourself.
              </Text>
            </VStack>
            <HStack gap={2} vAlign="center" wrap="wrap">
              <StatusText
                variant={connectedCount > 0 ? 'success' : 'neutral'}
                label={connectedCount > 0 ? `${connectedCount} connected` : 'Optional'}
              />
              {connectedCount > 0 && (
                <Button
                  label={`Sync ${formatMonth(activeReturnPeriod)}`}
                  variant="primary"
                  size="sm"
                  isLoading={isSyncing}
                  isDisabled={Boolean(status?.offline_mode)}
                  onClick={() => void handleSyncMonth()}
                />
              )}
            </HStack>
          </HStack>

          {status?.offline_mode && (
            <Banner
              status="info"
              collapsible={false}
              title="Offline mode is active"
              description="Lemon does not go online in this mode, so live sync is paused."
            />
          )}

          {syncNotice && (
            <Banner
              status={syncNotice.status}
              collapsible={false}
              title="Sync complete"
              description={syncNotice.text}
            />
          )}

          <List density="spacious" hasDividers>
            {orderedProviders.map((prov) => {
              const info = providerInfo(prov);
              const meta = PROVIDER_META[prov];
              const isConn = Boolean(info?.connected);
              const detail = isConn
                ? info?.account_hint
                  ? `${meta.subtitle} · ${info.account_hint}`
                  : meta.subtitle
                : meta.subtitle;
              return (
                <ListItem
                  key={prov}
                  label={meta.title}
                  description={detail}
                  startContent={
                    <StatusDot
                      variant={isConn ? 'success' : 'neutral'}
                      label={isConn ? 'Connected' : 'Not connected'}
                    />
                  }
                  endContent={
                    <Button
                      label={isConn ? 'Manage' : 'Connect'}
                      variant={isConn ? 'ghost' : 'secondary'}
                      size="sm"
                      onClick={() => setActiveDialog(prov)}
                    />
                  }
                />
              );
            })}
          </List>

          {status?.last_sync_summary && (
            <Text type="supporting" color="secondary">
              {status.last_sync_summary}
            </Text>
          )}
        </VStack>
      </Card>

      {activeDialog && (
        <AppDialog
          title={PROVIDER_META[activeDialog].dialogTitle}
          isOpen
          onClose={() => {
            if (!busyAction) setActiveDialog(null);
          }}
          width={520}
          footer={
            <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
              <HStack gap={2}>
                {dialogInfo?.connected && (
                  <>
                    <Button
                      label="Test connection"
                      variant="secondary"
                      size="sm"
                      isLoading={busyAction === 'test'}
                      onClick={() => void handleTest(activeDialog)}
                    />
                    <Button
                      label="Disconnect"
                      variant="ghost"
                      size="sm"
                      isLoading={busyAction === 'disconnect'}
                      onClick={() => void handleDisconnect(activeDialog)}
                    />
                  </>
                )}
              </HStack>
              <HStack gap={2}>
                <Button
                  label="Cancel"
                  variant="ghost"
                  size="sm"
                  isDisabled={Boolean(busyAction)}
                  onClick={() => setActiveDialog(null)}
                />
                <Button
                  label="Save & connect"
                  variant="primary"
                  size="sm"
                  isLoading={busyAction === 'save'}
                  onClick={() => void handleSave(activeDialog)}
                />
              </HStack>
            </HStack>
          }>
          <VStack gap={3}>
            {activeDialog === 'shopify' && (
              <>
                <Banner
                  status="info"
                  collapsible={false}
                  title="You do not need this to use Lemon"
                  description="In Shopify, open Orders, press Export, and drop that file into Lemon. A connection only saves you that monthly step."
                />
                <Text color="secondary">
                  {shopifyAuthMode === 'client_credentials'
                    ? 'To connect, create an app in the Shopify Dev Dashboard and copy its Client ID and Client Secret. The app and your store must belong to the same Shopify organization.'
                    : 'Only for stores that made their own app before 2026 and still have its access token.'}
                </Text>

                <TextInput
                  label="Store address"
                  placeholder="your-store.myshopify.com"
                  value={shopDomain}
                  onChange={setShopDomain}
                />

                {shopifyAuthMode === 'client_credentials' ? (
                  <>
                    <TextInput
                      label="Client ID"
                      placeholder="From Shopify Dev Dashboard"
                      value={shopClientId}
                      onChange={setShopClientId}
                    />
                    <TextInput
                      label="Client Secret"
                      type="password"
                      placeholder={
                        dialogInfo?.auth_mode === 'client_credentials' && dialogInfo.masked_secret
                          ? `Saved (${dialogInfo.masked_secret})`
                          : 'From Shopify Dev Dashboard'
                      }
                      value={shopClientSecret}
                      onChange={setShopClientSecret}
                    />
                  </>
                ) : (
                  <TextInput
                    label="Existing access token"
                    type="password"
                    placeholder={
                      dialogInfo?.auth_mode === 'legacy_token' && dialogInfo.masked_secret
                        ? `Saved (${dialogInfo.masked_secret})`
                        : 'Token from an existing pre-2026 custom app'
                    }
                    value={shopToken}
                    onChange={setShopToken}
                  />
                )}
                <HStack>
                  <Button
                    label={
                      shopifyAuthMode === 'client_credentials'
                        ? 'I have an old access token instead'
                        : 'Use a Client ID and Secret instead'
                    }
                    variant="ghost"
                    size="sm"
                    onClick={() =>
                      setShopifyAuthMode(
                        shopifyAuthMode === 'client_credentials'
                          ? 'legacy_token'
                          : 'client_credentials',
                      )
                    }
                  />
                </HStack>
              </>
            )}

            {activeDialog === 'razorpay' && (
              <>
                <Text color="secondary">
                  Find your read-only API Key ID and Secret in Razorpay Dashboard → Account &amp;
                  Settings → API Keys. Saved locally in your computer&apos;s vault.
                </Text>
                <TextInput
                  label="Key ID"
                  placeholder={dialogInfo?.account_hint ? `Saved (${dialogInfo.account_hint})` : 'Key ID'}
                  value={rzpKeyId}
                  onChange={setRzpKeyId}
                />
                <TextInput
                  label="Key Secret"
                  type="password"
                  placeholder={dialogInfo?.masked_secret ? `Saved (${dialogInfo.masked_secret})` : 'Key Secret'}
                  value={rzpKeySecret}
                  onChange={setRzpKeySecret}
                />
              </>
            )}

            {activeDialog === 'shiprocket' && (
              <>
                <Text color="secondary">
                  Use a Shiprocket API user login (Settings → API → Configure) to pull live
                  shipments and COD remittances. Saved locally in your computer&apos;s vault.
                </Text>
                <TextInput
                  label="API user email"
                  placeholder="api@yourbrand.in"
                  value={srEmail}
                  onChange={setSrEmail}
                />
                <TextInput
                  label="API user password"
                  type="password"
                  placeholder={dialogInfo?.masked_secret ? `Saved (${dialogInfo.masked_secret})` : 'Password'}
                  value={srPassword}
                  onChange={setSrPassword}
                />
              </>
            )}
          </VStack>
        </AppDialog>
      )}
    </>
  );
}
