import {useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {List, ListItem} from '@astryxdesign/core/List';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiGet, apiPost} from '../../lib/api';
import type {BrandProfile} from '../../lib/types';

interface ShopifyConnectSectionProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  onSynced: () => Promise<void>;
}

interface ShopifyDiffItem {
  diff_id: string;
  sku: string;
  title: string;
  can_apply_via_api: boolean;
  plain_english_title: string;
  plain_english_reason: string;
}

export function ShopifyConnectSection({profile, isSampleMode, onSynced}: ShopifyConnectSectionProps) {
  const showToast = useToast();
  const [shopDomain, setShopDomain] = useState(
    isSampleMode ? 'lemon-apparel-studio.myshopify.com' : '',
  );
  const [catalogJson, setCatalogJson] = useState('');
  const [summary, setSummary] = useState('');
  const [diffs, setDiffs] = useState<ShopifyDiffItem[]>([]);
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [policyNotice, setPolicyNotice] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setShopDomain(isSampleMode ? 'lemon-apparel-studio.myshopify.com' : '');
    setCatalogJson('');
    setSummary('');
    setDiffs([]);
    setSelectedIds([]);
    setPolicyNotice('');
  }, [isSampleMode]);

  async function handleCatalogUpload(file?: File) {
    if (!file) {
      return;
    }
    const text = await file.text();
    setCatalogJson(text);
    setSummary(`Loaded ${file.name}. Click "Scan store products" to inspect tax categories.`);
  }

  async function scanStoreCatalog() {
    let rawJson = catalogJson;
    let domain = shopDomain.trim();
    if (!rawJson) {
      if (!isSampleMode) {
        showToast({
          body: 'Enter your Shopify store domain and upload your Shopify catalog JSON first.',
          type: 'error',
          uniqueID: 'shopify-real-required',
        });
        return;
      }
      setIsBusy(true);
      const sampleRes = await apiGet<{
        shop_domain?: string;
        catalog_json?: string;
      }>('/api/v1/shopify/sample-catalog');
      if (sampleRes.ok && sampleRes.data.catalog_json) {
        rawJson = sampleRes.data.catalog_json;
        setCatalogJson(rawJson);
        if (sampleRes.data.shop_domain) {
          domain = sampleRes.data.shop_domain;
          setShopDomain(domain);
        }
      }
    } else {
      if (!isSampleMode && !domain) {
        showToast({
          body: 'Enter your Shopify store domain (e.g. your-store.myshopify.com) first.',
          type: 'error',
          uniqueID: 'shopify-domain-required',
        });
        return;
      }
      setIsBusy(true);
    }

    const auditRes = await apiPost<{
      diffs?: ShopifyDiffItem[];
      plain_english_summary?: string;
      policy_1_2_1_notice?: string;
    }>('/api/v1/shopify/audit', {
      shop_domain: domain,
      api_version: '2026-07',
      tax_mode: 'managed_mode',
      aato_inr: profile.prior_fy_turnover_inr || '0.00',
      seller_state: profile.brand_state,
      buyer_state: 'KA',
      catalog_json: rawJson,
    });
    setIsBusy(false);

    const foundDiffs = auditRes.data.diffs || [];
    setDiffs(foundDiffs);
    setSelectedIds(foundDiffs.filter((d) => d.can_apply_via_api).map((d) => d.diff_id));
    setSummary(auditRes.data.plain_english_summary || 'Store catalog checked.');
    setPolicyNotice(auditRes.data.policy_1_2_1_notice || '');
  }

  async function applyApprovedChanges() {
    if (!catalogJson || selectedIds.length === 0) {
      return;
    }
    setIsBusy(true);
    const res = await apiPost<{
      applied_count?: number;
      plain_english_summary?: string;
      error?: string;
    }>('/api/v1/shopify/apply-diffs', {
      shop_domain: shopDomain.trim(),
      api_version: '2026-07',
      tax_mode: 'managed_mode',
      aato_inr: profile.prior_fy_turnover_inr || '0.00',
      seller_state: profile.brand_state,
      buyer_state: 'KA',
      catalog_json: catalogJson,
      approved_diff_ids: selectedIds,
      explicit_founder_approval: true,
      execute_live: false,
      persist_audit: true,
    });
    setIsBusy(false);
    const msg = res.data.plain_english_summary || res.error || 'Shopify tax updates synced.';
    setSummary(msg);
    showToast({body: msg, type: res.ok ? 'info' : 'error', uniqueID: 'shopify-sync-ok'});
    await onSynced();
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Shopify Store Catalog &amp; Tax Sync</Heading>
            <Text type="supporting" color="secondary">
              Check your Shopify products for missing tax categories, wrong GST collections, and
              discount traps. Lemon never changes your store without your click.
            </Text>
          </VStack>
          <StatusDot
            variant={diffs.length > 0 ? 'warning' : 'neutral'}
            label={diffs.length > 0 ? `${diffs.length} updates` : 'Ready'}
          />
        </HStack>

        <HStack gap={2} vAlign="end" wrap="wrap">
          <TextInput
            label="Shopify store domain"
            placeholder="your-store.myshopify.com"
            value={shopDomain}
            onChange={setShopDomain}
            width={280}
          />
          {!isSampleMode && (
            <Button
              label={catalogJson ? 'Catalog JSON ready' : 'Upload catalog JSON'}
              variant="secondary"
              size="sm"
              isLoading={isBusy}
              onClick={() => fileRef.current?.click()}
            />
          )}
          <Button
            label="Scan store products"
            variant="secondary"
            size="sm"
            isLoading={isBusy}
            onClick={() => void scanStoreCatalog()}
          />
          <input
            ref={fileRef}
            type="file"
            accept=".json,application/json"
            hidden
            onChange={(e) => {
              void handleCatalogUpload(e.target.files?.[0]);
              e.target.value = '';
            }}
          />
        </HStack>

        {summary && <Text type="supporting">{summary}</Text>}

        {diffs.length > 0 && (
          <VStack gap={2}>
            <List density="compact" hasDividers>
              {diffs.slice(0, 6).map((d) => (
                <ListItem
                  key={d.diff_id}
                  label={d.plain_english_title || d.title}
                  description={d.plain_english_reason}
                  endContent={
                    <StatusDot
                      variant={d.can_apply_via_api ? 'accent' : 'warning'}
                      label={d.can_apply_via_api ? 'Auto-fixable' : 'Manual review'}
                    />
                  }
                />
              ))}
            </List>
            {selectedIds.length > 0 && (
              <HStack>
                <Button
                  label={`Approve & apply ${selectedIds.length} safe update(s)`}
                  variant="primary"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void applyApprovedChanges()}
                />
              </HStack>
            )}
          </VStack>
        )}

        {policyNotice && <CADetailsDisclosure details={policyNotice} />}
      </VStack>
    </Card>
  );
}
