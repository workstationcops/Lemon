import {useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {List, ListItem} from '@astryxdesign/core/List';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {StatusText} from '../../components/StatusText';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {
  apiGet,
  apiPost,
  getLiveSyncStatus,
  pullShopifyCatalogLive,
  saveHsnOverride,
} from '../../lib/api';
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

interface ShopifyHsnSuggestion {
  sku: string;
  title: string;
  current_hsn: string;
  suggested_hsn: string;
  hsn_description: string;
  gst_rate_pct: string | null;
  confidence: string;
  can_confirm_override: boolean;
  plain_english_explanation: string;
}

interface Findings {
  diffs?: ShopifyDiffItem[];
  hsn_suggestions?: ShopifyHsnSuggestion[];
}

/** The check of the last product file that was dropped into Lemon. */
interface LastCheck {
  filename: string;
  result: Findings & {catalog_json: string; products_scanned: number; executable_diffs_count: number};
}

function productsText(found: LastCheck['result']): string {
  const products = `${found.products_scanned} ${found.products_scanned === 1 ? 'product' : 'products'} checked`;
  return found.executable_diffs_count > 0
    ? `${products}, ${found.executable_diffs_count} ready for your OK.`
    : `${products}.`;
}

export function ShopifyConnectSection({profile, isSampleMode, onSynced}: ShopifyConnectSectionProps) {
  const showToast = useToast();
  const [shopDomain, setShopDomain] = useState(
    isSampleMode ? 'lemon-apparel-studio.myshopify.com' : '',
  );
  const [catalogJson, setCatalogJson] = useState('');
  const [summary, setSummary] = useState('');
  const [diffs, setDiffs] = useState<ShopifyDiffItem[]>([]);
  const [hsnSuggestions, setHsnSuggestions] = useState<ShopifyHsnSuggestion[]>([]);
  const [savedSkus, setSavedSkus] = useState<Record<string, boolean>>({});
  const [savingSku, setSavingSku] = useState('');
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [shopifyConnected, setShopifyConnected] = useState(false);
  const [isBusy, setIsBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    setShopDomain(isSampleMode ? 'lemon-apparel-studio.myshopify.com' : '');
    setCatalogJson('');
    setSummary('');
    setDiffs([]);
    setHsnSuggestions([]);
    setSavedSkus({});
    setSavingSku('');
    setSelectedIds([]);
    void getLiveSyncStatus().then((res) => {
      if (res.ok) {
        const shop = res.data.providers.find((p) => p.provider === 'shopify');
        setShopifyConnected(Boolean(shop?.connected && !res.data.offline_mode));
        if (!isSampleMode && shop?.account_hint) {
          setShopDomain(shop.account_hint);
        }
      }
    });
    if (isSampleMode) {
      return;
    }
    void apiGet<{check: LastCheck | null}>('/api/v1/shopify/last-check').then((res) => {
      const last = res.ok ? res.data.check : null;
      if (!last) {
        return;
      }
      setCatalogJson(last.result.catalog_json);
      showFindings(last.result);
      setSummary(`${last.filename}: ${productsText(last.result)}`);
    });
  }, [isSampleMode, profile.brand_id]);

  function showFindings(found: Findings) {
    const foundDiffs = found.diffs ?? [];
    setDiffs(foundDiffs);
    setHsnSuggestions(found.hsn_suggestions ?? []);
    setSelectedIds(foundDiffs.filter((d) => d.can_apply_via_api).map((d) => d.diff_id));
  }

  async function pullLiveCatalog() {
    setIsBusy(true);
    const res = await pullShopifyCatalogLive({
      shop_domain: shopDomain.trim() || undefined,
      api_version: '2026-07',
      tax_mode: 'managed_mode',
      aato_inr: profile.prior_fy_turnover_inr || '0.00',
      seller_state: profile.brand_state,
    });
    setIsBusy(false);
    if (!res.ok || !res.data.catalog_json) {
      const msg = res.data.error || res.error || 'Could not pull your Shopify catalog live.';
      setSummary(msg);
      showToast({body: msg, type: 'error', uniqueID: 'shopify-pull-err'});
      return;
    }
    if (res.data.shop_domain) {
      setShopDomain(res.data.shop_domain);
    }
    setCatalogJson(res.data.catalog_json);
    showFindings(res.data.audit ?? {});
    const msg =
      res.data.audit?.plain_english_summary ||
      `Pulled ${res.data.products_pulled ?? 0} live Shopify product(s).`;
    setSummary(msg);
    showToast({body: msg, type: 'info', uniqueID: 'shopify-pull-ok'});
    await onSynced();
  }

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
      hsn_suggestions?: ShopifyHsnSuggestion[];
      plain_english_summary?: string;
      error?: string;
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
    const foundSuggestions = auditRes.data.hsn_suggestions || [];
    showFindings(auditRes.data);
    if (!auditRes.ok && foundDiffs.length === 0 && foundSuggestions.length === 0) {
      const errMsg =
        auditRes.data.plain_english_summary ||
        auditRes.data.error ||
        auditRes.error ||
        'Could not audit this Shopify catalog.';
      setSummary(errMsg);
      showToast({body: errMsg, type: 'error', uniqueID: 'shopify-audit-err'});
      return;
    }
    setSummary(auditRes.data.plain_english_summary || 'Store catalog checked.');
  }

  async function saveSuggestedTaxCode(suggestion: ShopifyHsnSuggestion) {
    if (!suggestion.can_confirm_override || suggestion.suggested_hsn === 'needs_ca_hsn_review') {
      return;
    }
    setSavingSku(suggestion.sku);
    const res = await saveHsnOverride({
      sku: suggestion.sku,
      hsn_code: suggestion.suggested_hsn,
      description: suggestion.hsn_description || suggestion.title,
      notes: 'Confirmed from Shopify tax code suggestion',
      company_id: profile.brand_id || undefined,
    });
    setSavingSku('');
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not save this tax code right now.',
        type: 'error',
        uniqueID: `shopify-hsn-err-${suggestion.sku}`,
      });
      return;
    }
    setSavedSkus((prev) => ({...prev, [suggestion.sku]: true}));
    showToast({
      body: `Saved HSN ${suggestion.suggested_hsn} for ${suggestion.sku}.`,
      type: 'info',
      uniqueID: `shopify-hsn-ok-${suggestion.sku}`,
    });
    await onSynced();
  }

  async function applyApprovedChanges(executeLive: boolean) {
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
      execute_live: executeLive,
      persist_audit: true,
    });
    setIsBusy(false);
    const msg = res.data.plain_english_summary || res.error || 'Shopify tax updates synced.';
    setSummary(msg);
    showToast({body: msg, type: res.ok ? 'info' : 'error', uniqueID: 'shopify-sync-ok'});
    await onSynced();
  }

  return (
      <VStack gap={3}>
        <Text type="supporting" color="secondary">
          Lemon looks for products with a missing or wrong GST rate, and for discounts that change
          the rate. It never changes your store without your click.
        </Text>
        {diffs.length > 0 && (
          <StatusText variant="warning" label={`${diffs.length} products to look at`} />
        )}

        <HStack gap={2} vAlign="end" wrap="wrap">
          <TextInput
            label="Shopify store domain"
            placeholder="your-store.myshopify.com"
            value={shopDomain}
            onChange={setShopDomain}
            width={280}
          />
          {shopifyConnected && !isSampleMode && (
            <Button
              label="Pull live catalog"
              variant="primary"
              size="sm"
              isLoading={isBusy}
              onClick={() => void pullLiveCatalog()}
            />
          )}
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

        {hsnSuggestions.length > 0 && (
          <VStack gap={2}>
            <Text weight="medium">Suggested product tax codes</Text>
            <List density="compact" hasDividers>
              {hsnSuggestions.map((s, idx) => {
                const isSaved = Boolean(savedSkus[s.sku]);
                const canSave =
                  s.can_confirm_override && s.suggested_hsn !== 'needs_ca_hsn_review';
                const rateNote = s.gst_rate_pct ? `${s.gst_rate_pct}% GST` : '';
                const headingText = canSave
                  ? `${s.title} (${s.sku}) → HSN ${s.suggested_hsn}${rateNote ? ` (${rateNote})` : ''}`
                  : `${s.title} (${s.sku}) — Check with your CA`;
                return (
                  <ListItem
                    key={`${s.sku}-${idx}`}
                    label={headingText}
                    description={s.plain_english_explanation}
                    endContent={
                      isSaved ? (
                        <StatusDot variant="success" label="Saved" />
                      ) : canSave ? (
                        <Button
                          label="Save this tax code?"
                          variant="primary"
                          size="sm"
                          isLoading={savingSku === s.sku}
                          onClick={() => void saveSuggestedTaxCode(s)}
                        />
                      ) : (
                        <StatusDot variant="warning" label="CA check" />
                      )
                    }
                  />
                );
              })}
            </List>
          </VStack>
        )}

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
              <HStack gap={2} wrap="wrap">
                {shopifyConnected && !isSampleMode && (
                  <Button
                    label={`Approve & push ${selectedIds.length} tax fix(es) live`}
                    variant="primary"
                    size="sm"
                    isLoading={isBusy}
                    onClick={() => void applyApprovedChanges(true)}
                  />
                )}
                <Button
                  label={
                    shopifyConnected && !isSampleMode
                      ? `Preview dry-run (${selectedIds.length})`
                      : `Approve & apply ${selectedIds.length} safe update(s)`
                  }
                  variant={shopifyConnected && !isSampleMode ? 'secondary' : 'primary'}
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void applyApprovedChanges(false)}
                />
              </HStack>
            )}
          </VStack>
        )}

        {(diffs.length > 0 || hsnSuggestions.length > 0) && (
          <CADetailsDisclosure
            details={`Store: ${shopDomain || 'not set'} | API: 2026-07`}
          />
        )}
      </VStack>
  );
}
