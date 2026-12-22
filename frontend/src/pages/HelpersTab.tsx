import {Suspense, lazy, useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Dialog, DialogHeader} from '@astryxdesign/core/Dialog';
import {Divider} from '@astryxdesign/core/Divider';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Icon} from '@astryxdesign/core/Icon';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Switch} from '@astryxdesign/core/Switch';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {ChevronRightIcon} from '@heroicons/react/24/outline';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {apiGet, apiPost, downloadCompleteCAAuditPack} from '../lib/api';
import {
  INDIAN_STATES,
  formatInr,
  formatPctFromRate,
  getCurrentReturnPeriod,
  getTodayIsoDate,
  isCorporateEntity,
} from '../lib/constants';
import type {BrandProfile, HelperId} from '../lib/types';

const BrowserCopilotPanel = lazy(() =>
  import('../components/BrowserCopilotPanel').then((m) => ({
    default: m.BrowserCopilotPanel,
  })),
);

const HSNOverridesSection = lazy(() =>
  import('../features/setup/HSNOverridesSection').then((m) => ({
    default: m.HSNOverridesSection,
  })),
);

interface HelpersTabProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  defaultAuditPeriod?: string;
  openHelper: HelperId | null;
  onSelectHelper: (helper: HelperId | null) => void;
}

const LAUNCH_CATEGORIES = [
  {value: 'apparel', label: 'Clothing & Apparel'},
  {value: 'footwear', label: 'Footwear'},
  {value: 'skincare_cosmetics', label: 'Skincare & Beauty'},
  {value: 'ayush_wellness', label: 'Wellness & Supplements'},
  {value: 'packaged_food', label: 'Packaged Food & Beverages'},
  {value: 'coffee_tea', label: 'Coffee & Tea'},
  {value: 'bags_leather', label: 'Bags & Accessories'},
  {value: 'home_decor', label: 'Home & Living'},
];

const HELPER_ROWS: Array<{id: HelperId; title: string; summary: string}> = [
  {
    id: 'price_check',
    title: 'Check a product price or discount',
    summary: 'Spot discount GST traps, look up product tax rates by name, or check combo packs.',
  },
  {
    id: 'invoice',
    title: 'Create a clean GST invoice',
    summary: 'Make a compliant tax bill for a customer or business buyer in 30 seconds.',
  },
  {
    id: 'ads_software',
    title: 'Meta Ads & foreign software tax',
    summary: 'See ad TDS refunds and dollar software tax (₹0 net extra cost).',
  },
  {
    id: 'launch',
    title: 'Start a new brand (Free Launch Helper)',
    summary: 'Free Udyam setup, GST document check, launch pricing, and brand name check.',
  },
  {
    id: 'schemes_roc',
    title: 'ROC Deadline Tracker & CA Audit Data Room',
    summary:
      'Honest scheme eligibility, MCA/ROC due dates, Sec 403 late-fee exposure, and offline CA Audit Data Room ZIP.',
  },
  {
    id: 'portal_copilot',
    title: 'Help me on a government website',
    summary: 'Guided steps on GST, Udyam, or Trademark sites while you stay in full control.',
  },
  {
    id: 'scale',
    title: 'Multi-channel & high-growth tools',
    summary:
      'Amazon, Flipkart, Blinkit, Zepto payouts, branch tax splits, E-Invoices, and product HSN codes.',
  },
];

export function HelpersTab({
  profile,
  isSampleMode,
  defaultAuditPeriod,
  openHelper,
  onSelectHelper,
}: HelpersTabProps) {
  const showToast = useToast();

  // 1. Price / HSN checker state
  const [priceTab, setPriceTab] = useState<'discount' | 'hsn' | 'combo'>('discount');
  const [mrp, setMrp] = useState('2999.00');
  const [discount, setDiscount] = useState('449.85');
  const [buyerState, setBuyerState] = useState('KA');
  const [priceResult, setPriceResult] = useState<Record<string, unknown> | null>(null);
  const [hsnQuery, setHsnQuery] = useState('soap');
  const [hsnEntries, setHsnEntries] = useState<
    Array<{code: string; description: string; flat_rate: string; rate_rule: string}>
  >([]);
  const [comboPrice, setComboPrice] = useState('1499.00');
  const [comboRes, setComboRes] = useState<Record<string, unknown> | null>(null);

  // 2. Invoice maker state
  const [invNo, setInvNo] = useState(isSampleMode ? 'LMN/2627/041' : 'INV/001');
  const [invBuyerName, setInvBuyerName] = useState(isSampleMode ? 'Aarav Retail Store' : '');
  const [invBuyerState, setInvBuyerState] = useState('KA');
  const [invBuyerGstin, setInvBuyerGstin] = useState('');
  const [invItemName, setInvItemName] = useState(isSampleMode ? 'Organic Cotton T-Shirt' : '');
  const [invPrice, setInvPrice] = useState(isSampleMode ? '1499.00' : '1000.00');
  const [invResult, setInvResult] = useState<Record<string, unknown> | null>(null);

  // 3. Ads & USD SaaS state
  const [usdAmt, setUsdAmt] = useState('39.00');
  const [fxRate, setFxRate] = useState('85.00');
  const [rcmResult, setRcmResult] = useState<Record<string, unknown> | null>(null);
  const [adSpend, setAdSpend] = useState('120000.00');
  const [adsResult, setAdsResult] = useState<Record<string, unknown> | null>(null);

  // 4. Launch wizard state
  const [launchStep, setLaunchStep] = useState(0);
  const [launchCategory, setLaunchCategory] = useState('apparel');
  const [launchModel, setLaunchModel] = useState('contract_job_work_own_design');
  const [udyamRes, setUdyamRes] = useState<Record<string, unknown> | null>(null);
  const [premisesType, setPremisesType] = useState('rented');
  const [shipsInterstate, setShipsInterstate] = useState(true);
  const [regRes, setRegRes] = useState<Record<string, unknown> | null>(null);
  const [tmBrand, setTmBrand] = useState(profile.brand_name || '');
  const [tmRes, setTmRes] = useState<Record<string, unknown> | null>(null);

  // 5. Schemes & ROC state
  const [overviewRes, setOverviewRes] = useState<Record<string, unknown> | null>(null);
  const [rocRes, setRocRes] = useState<Record<string, unknown> | null>(null);
  const [isAuditDownloading, setIsAuditDownloading] = useState(false);

  // 6. Scale tools state
  const [scaleSummary, setScaleSummary] = useState('');
  const [scaleCaDetails, setScaleCaDetails] = useState('');

  const [isBusy, setIsBusy] = useState(false);

  useEffect(() => {
    setOverviewRes(null);
    setRocRes(null);
    setScaleSummary('');
    setScaleCaDetails('');
    setTmBrand(profile.brand_name || '');
    setInvNo(isSampleMode ? 'LMN/2627/041' : 'INV/001');
  }, [
    isSampleMode,
    profile.brand_name,
    profile.entity_type,
    profile.brand_gstin,
    profile.brand_state,
    profile.prior_fy_turnover_inr,
  ]);

  useEffect(() => {
    if (openHelper === 'price_check' && priceTab === 'hsn' && hsnEntries.length === 0) {
      void runHsnSearch();
    }
    if (openHelper === 'schemes_roc' && overviewRes === null) {
      void loadSchemesAndRoc();
    }
  }, [openHelper, priceTab, overviewRes]);

  async function downloadAuditPackFromHelper() {
    const period = defaultAuditPeriod || getCurrentReturnPeriod();
    setIsAuditDownloading(true);
    const res = await downloadCompleteCAAuditPack(period, profile.brand_id || undefined);
    setIsAuditDownloading(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not build the Complete CA Audit Pack ZIP.',
        type: 'error',
        uniqueID: 'helper-audit-pack-err',
      });
      return;
    }
    showToast({
      body: `Downloaded ${res.filename} (${res.filesCount} files, SHA-256 ${res.sha256.slice(0, 12)}...).`,
      type: 'info',
      uniqueID: 'helper-audit-pack-ok',
    });
  }

  async function runPriceCheck() {
    setIsBusy(true);
    const res = await apiPost<Record<string, unknown>>('/api/v1/audit/gst2-check', {
      mrp,
      discount,
      seller_state: profile.brand_state,
      buyer_state: buyerState,
    });
    setIsBusy(false);
    setPriceResult(res.data);
  }

  async function runHsnSearch() {
    setIsBusy(true);
    const res = await apiGet<{
      entries?: Array<{code: string; description: string; flat_rate: string; rate_rule: string}>;
    }>(`/api/v1/hsn/catalog?q=${encodeURIComponent(hsnQuery)}`);
    setIsBusy(false);
    setHsnEntries((res.data.entries || []).slice(0, 8));
  }

  async function runComboCheck() {
    setIsBusy(true);
    const res = await apiPost<Record<string, unknown>>('/api/v1/gst/check-multi', {
      seller_state: profile.brand_state,
      buyer_state: buyerState,
      aato_inr: profile.prior_fy_turnover_inr || '0.00',
      is_combo_pack: true,
      combo_price_inclusive: comboPrice,
      items: [
        {
          sku: 'COMBO-TEE',
          description: 'Cotton T-Shirt',
          hsn_code: '610910',
          quantity: '1',
          mrp_inclusive: '999.00',
          discount_amount: '0.00',
        },
        {
          sku: 'COMBO-SERUM',
          description: 'Skincare Serum',
          hsn_code: '330499',
          quantity: '1',
          mrp_inclusive: '799.00',
          discount_amount: '0.00',
        },
      ],
    });
    setIsBusy(false);
    setComboRes(res.data);
  }

  async function runGenerateInvoice() {
    const sellerGstin = isSampleMode
      ? profile.brand_gstin || '27AABCL1234C1Z4'
      : profile.brand_gstin.trim();
    if (!isSampleMode && !sellerGstin) {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup → Business Details to generate GST invoices.',
        type: 'error',
        uniqueID: 'inv-gstin-required',
      });
      return;
    }
    setIsBusy(true);
    const res = await apiPost<Record<string, unknown>>('/api/v1/invoices/generate', {
      invoice_no: invNo.trim() || (isSampleMode ? 'LMN/2627/041' : 'INV/001'),
      invoice_date: getTodayIsoDate(),
      supplier_name: profile.brand_name,
      supplier_gstin: sellerGstin,
      supplier_address: `${profile.brand_state}, India`,
      supplier_state: profile.brand_state,
      buyer_name: invBuyerName.trim() || 'Customer',
      buyer_gstin: invBuyerGstin.trim().toUpperCase(),
      buyer_address: `${invBuyerState}, India`,
      buyer_state: invBuyerState,
      aato_inr: profile.prior_fy_turnover_inr || '0.00',
      items: [
        {
          sku: 'SKU-01',
          description: invItemName.trim() || 'Product Item',
          hsn_code: '610910',
          quantity: '1',
          mrp_inclusive: invPrice,
          discount_amount: '0.00',
        },
      ],
    });
    setIsBusy(false);
    setInvResult(res.data);
  }

  async function runAdsAndSoftware() {
    setIsBusy(true);
    const [rcm, ads] = await Promise.all([
      apiPost<Record<string, unknown>>('/api/v1/audit/rcm-check', {
        usd_amount: usdAmt,
        fx_rate: fxRate,
      }),
      apiPost<Record<string, unknown>>('/api/v1/tds/meta-check', {
        entity_type: profile.entity_type,
        prior_fy_turnover_inr: profile.prior_fy_turnover_inr || '0.00',
        vendor_kind: 'meta_india',
        invoice_taxable_inr: adSpend,
        fy_cumulative_spend_inr: adSpend,
      }),
    ]);
    setIsBusy(false);
    setRcmResult(rcm.data);
    setAdsResult(ads.data);
  }

  async function runLaunchStepCheck() {
    setIsBusy(true);
    if (launchStep === 0) {
      const res = await apiPost<Record<string, unknown>>('/api/v1/launch/udyam-advisor', {
        entity_type: profile.entity_type,
        category_key: launchCategory,
        activity_model: launchModel,
        plant_machinery_investment_inr: '500000.00',
        annual_turnover_inr: profile.prior_fy_turnover_inr || '0.00',
        plans_trademark_filing: true,
        planned_tm_classes: 2,
      });
      setUdyamRes(res.data);
    } else if (launchStep === 1) {
      const res = await apiPost<Record<string, unknown>>('/api/v1/launch/reg01-preflight', {
        entity_type: profile.entity_type,
        brand_state: profile.brand_state,
        premises_type: premisesType,
        expected_annual_turnover_inr: profile.prior_fy_turnover_inr || '0.00',
        ships_interstate: shipsInterstate,
      });
      setRegRes(res.data);
    } else if (launchStep === 2) {
      const res = await apiPost<Record<string, unknown>>('/api/v1/launch/trademark-check', {
        brand_name: tmBrand.trim() || profile.brand_name,
        category_keys: [launchCategory],
        include_class_35_retail: true,
        entity_type: profile.entity_type,
        has_udyam_or_dpiit: true,
      });
      setTmRes(res.data);
    }
    setIsBusy(false);
  }

  async function loadSchemesAndRoc() {
    setIsBusy(true);
    if (isSampleMode) {
      const profRes = await apiGet<{default_profile?: Record<string, unknown>}>(
        '/api/v1/compliance/sample-profile',
      );
      const baseProf = profRes.data.default_profile || {};
      const ov = await apiPost<Record<string, unknown>>('/api/v1/compliance/overview', {
        ...baseProf,
        brand_name: profile.brand_name,
        entity_type: profile.entity_type,
        brand_state: profile.brand_state,
        brand_gstin: profile.brand_gstin,
        prior_fy_turnover_inr: profile.prior_fy_turnover_inr || '0.00',
        use_workspace_books: true,
      });
      setOverviewRes(ov.data);

      if (isCorporateEntity(profile.entity_type)) {
        const rocSample = await apiGet<{presets?: Record<string, unknown>}>('/api/v1/roc/sample-bundle');
        const preset = (rocSample.data.presets?.pvt_ltd_clean_all_filed || {}) as Record<
          string,
          unknown
        >;
        const roc = await apiPost<Record<string, unknown>>('/api/v1/roc/evaluate', {
          ...preset,
          brand_name: profile.brand_name,
          entity_type: profile.entity_type,
          persist_audit: false,
        });
        setRocRes(roc.data);
      } else {
        setRocRes(null);
      }
      setIsBusy(false);
      return;
    }

    const realTurnover = profile.prior_fy_turnover_inr || '0.00';
    const ov = await apiPost<Record<string, unknown>>('/api/v1/compliance/overview', {
      brand_name: profile.brand_name,
      entity_type: profile.entity_type,
      brand_state: profile.brand_state,
      brand_gstin: profile.brand_gstin,
      prior_fy_turnover_inr: realTurnover,
      aato_inr: realTurnover,
      gst_registered: Boolean(profile.brand_gstin.trim()),
      exports_goods: false,
      export_turnover_inr: '0.00',
      uses_foreign_saas_usd: false,
      runs_meta_india_ads: false,
      buys_from_micro_small_vendors: false,
      plans_trademark_filing: false,
      as_of_date: getTodayIsoDate(),
      use_workspace_books: true,
    });
    setOverviewRes(ov.data);
    setRocRes(null);
    setIsBusy(false);
  }

  async function runMultiChannelSample() {
    setIsBusy(true);
    const sample = await apiGet<{
      multichannel_default?: Record<string, unknown>;
      isd_default?: Record<string, unknown>;
    }>('/api/v1/multichannel/sample-bundle');
    const mc = await apiPost<Record<string, unknown>>('/api/v1/multichannel/reconcile', {
      ...(sample.data.multichannel_default || {}),
      brand_name: profile.brand_name,
      persist_audit: false,
    });
    setIsBusy(false);
    setScaleSummary(String(mc.data.plain_english_summary || 'Multi-channel check finished.'));
    setScaleCaDetails(
      `Net sales: ${formatInr(String(mc.data.net_sales_revenue_inr || '0'))} | ` +
        `Marketplace TCS (0.5%): ${formatInr(String(mc.data.total_statutory_tcs_inr || '0'))} | ` +
        `Stock transfer value: ${formatInr(String(mc.data.stock_transfer_value_inr || '0'))}`,
    );
  }

  return (
    <VStack gap={4} maxWidth={800}>
      <VStack gap={1}>
        <Heading level={2}>Focused Helpers</Heading>
        <Text color="secondary">
          Open a single tool when you need it — no clutter on your everyday screen.
        </Text>
      </VStack>

      <List density="spacious" hasDividers edge="flush">
        {HELPER_ROWS.map((row) => (
          <ListItem
            key={row.id}
            label={row.title}
            description={
              <Text type="supporting" color="secondary">
                {row.summary}
              </Text>
            }
            onClick={() => onSelectHelper(row.id)}
            endContent={<Icon icon={ChevronRightIcon} size="sm" color="secondary" />}
          />
        ))}
      </List>

      {/* Helper 1: Price, Discount & HSN */}
      <Dialog
        isOpen={openHelper === 'price_check'}
        onOpenChange={(open) => !open && onSelectHelper(null)}
        width={560}
        padding={5}>
        <VStack gap={4}>
          <DialogHeader
            title="Check a product price or discount"
            onOpenChange={(open) => !open && onSelectHelper(null)}
          />
          <TabList
            hasDivider
            value={priceTab}
            onChange={(v) => setPriceTab(v as 'discount' | 'hsn' | 'combo')}>
            <Tab value="discount" label="Price & Discount" />
            <Tab value="hsn" label="Search product tax rate" />
            <Tab value="combo" label="Gift / Combo pack" />
          </TabList>

          {priceTab === 'discount' && (
            <VStack gap={3}>
              <FormLayout>
                <TextInput label="Sticker price (MRP ₹)" value={mrp} onChange={setMrp} />
                <TextInput
                  label="Discount amount (₹)"
                  value={discount}
                  onChange={setDiscount}
                />
                <Selector
                  label="Customer's state"
                  options={INDIAN_STATES}
                  value={buyerState}
                  onChange={(v) => v && setBuyerState(v)}
                />
              </FormLayout>
              <Button
                label="Check GST impact"
                variant="primary"
                isLoading={isBusy}
                onClick={() => void runPriceCheck()}
              />
              {priceResult && (
                <Card padding={4} variant="muted">
                  <VStack gap={2}>
                    <HStack gap={2} vAlign="center">
                      <StatusDot
                        variant={
                          Boolean(
                            priceResult.over_tax_risk &&
                              String(priceResult.over_tax_risk) !== '0.00',
                          ) ||
                          (Array.isArray(priceResult.warnings) &&
                            priceResult.warnings.length > 0)
                            ? 'warning'
                            : 'success'
                        }
                        label="Checked"
                      />
                      <Text weight="semibold">
                        Final price {formatInr(String(priceResult.paid_amount || '0'))} · GST{' '}
                        {formatPctFromRate(String(priceResult.gst_rate || '0.05'))} (
                        {formatInr(String(priceResult.total_tax || '0'))} tax)
                      </Text>
                    </HStack>
                    {Array.isArray(priceResult.warnings) &&
                      priceResult.warnings.map((w, idx) => <Text key={idx}>{String(w)}</Text>)}
                    <CADetailsDisclosure
                      details={`Taxable value: ${formatInr(String(priceResult.taxable_value || '0'))} | Over-tax risk: ${formatInr(String(priceResult.over_tax_risk || '0'))}`}
                    />
                  </VStack>
                </Card>
              )}
            </VStack>
          )}

          {priceTab === 'hsn' && (
            <VStack gap={3}>
              <HStack gap={2} vAlign="end">
                <TextInput
                  label="Type a product name (no codes needed)"
                  placeholder="e.g. soap, hoodie, face serum, courier"
                  value={hsnQuery}
                  onChange={setHsnQuery}
                  onEnter={() => void runHsnSearch()}
                />
                <Button
                  label="Search"
                  variant="primary"
                  isLoading={isBusy}
                  onClick={() => void runHsnSearch()}
                />
              </HStack>
              <List density="compact" hasDividers>
                {hsnEntries.map((entry) => (
                  <ListItem
                    key={entry.code}
                    label={entry.description}
                    description={`HSN ${entry.code}`}
                    endContent={
                      <Text weight="medium">
                        {entry.rate_rule === 'value_threshold_2500'
                          ? '5% / 18%'
                          : formatPctFromRate(entry.flat_rate)}
                      </Text>
                    }
                  />
                ))}
              </List>
            </VStack>
          )}

          {priceTab === 'combo' && (
            <VStack gap={3}>
              <Text color="secondary">
                When two items with different tax rates (like a 5% t-shirt and an 18% serum) are
                sold in one sealed gift box, GST applies at the highest rate in the box.
              </Text>
              <TextInput
                label="Combo box selling price (₹)"
                value={comboPrice}
                onChange={setComboPrice}
              />
              <Button
                label="Check combo tax"
                variant="primary"
                isLoading={isBusy}
                onClick={() => void runComboCheck()}
              />
              {comboRes && (
                <Card padding={4} variant="muted">
                  <VStack gap={2}>
                    <Text>{String(comboRes.plain_english_summary || 'Checked combo tax.')}</Text>
                    <CADetailsDisclosure
                      details={`Total tax: ${formatInr(String(comboRes.total_tax || '0'))}`}
                    />
                  </VStack>
                </Card>
              )}
            </VStack>
          )}
        </VStack>
      </Dialog>

      {/* Helper 2: GST Invoice Maker */}
      <Dialog
        isOpen={openHelper === 'invoice'}
        onOpenChange={(open) => !open && onSelectHelper(null)}
        width={560}
        padding={5}>
        <VStack gap={4}>
          <DialogHeader
            title="Create a clean GST invoice"
            onOpenChange={(open) => !open && onSelectHelper(null)}
          />
          <FormLayout>
            <TextInput label="Invoice number" value={invNo} onChange={setInvNo} />
            <TextInput label="Customer or business name" value={invBuyerName} onChange={setInvBuyerName} />
            <Selector
              label="Customer's state"
              options={INDIAN_STATES}
              value={invBuyerState}
              onChange={(v) => v && setInvBuyerState(v)}
            />
            <TextInput
              label="Buyer GST number"
              isOptional
              placeholder="Leave blank for individual customer"
              value={invBuyerGstin}
              onChange={setInvBuyerGstin}
            />
            <TextInput label="Product name" value={invItemName} onChange={setInvItemName} />
            <TextInput label="Selling price including GST (₹)" value={invPrice} onChange={setInvPrice} />
          </FormLayout>
          <Button
            label="Generate invoice preview"
            variant="primary"
            isLoading={isBusy}
            onClick={() => void runGenerateInvoice()}
          />
          {invResult && (
            <Card padding={4} variant="muted">
              <VStack gap={2}>
                <Heading level={4}>
                  Invoice {String(invResult.invoice_no || invNo)} ·{' '}
                  {formatInr(String(invResult.grand_total || invPrice))}
                </Heading>
                <MetadataList orientation="vertical">
                  <MetadataListItem label="From">{profile.brand_name}</MetadataListItem>
                  <MetadataListItem label="To">{invBuyerName}</MetadataListItem>
                  <MetadataListItem label="Tax included">
                    {formatInr(String(invResult.total_tax || '0'))}
                  </MetadataListItem>
                </MetadataList>
                <CADetailsDisclosure
                  details={String(invResult.plain_english_summary || 'Compliant Rule 46 invoice.')}
                />
              </VStack>
            </Card>
          )}
        </VStack>
      </Dialog>

      {/* Helper 3: Meta Ads & Foreign Software Tax */}
      <Dialog
        isOpen={openHelper === 'ads_software'}
        onOpenChange={(open) => !open && onSelectHelper(null)}
        width={540}
        padding={5}>
        <VStack gap={4}>
          <DialogHeader
            title="Meta Ads & foreign software tax"
            onOpenChange={(open) => !open && onSelectHelper(null)}
          />
          <FormLayout>
            <TextInput label="Foreign software bill ($ USD)" value={usdAmt} onChange={setUsdAmt} />
            <TextInput label="Dollar exchange rate (₹/USD)" value={fxRate} onChange={setFxRate} />
            <TextInput label="Monthly Meta India ad spend (₹)" value={adSpend} onChange={setAdSpend} />
          </FormLayout>
          <Button
            label="Calculate tax & credits"
            variant="primary"
            isLoading={isBusy}
            onClick={() => void runAdsAndSoftware()}
          />
          {rcmResult && (
            <Card padding={4} variant="muted">
              <VStack gap={2}>
                <Text>{String(rcmResult.plain_english || '')}</Text>
                {adsResult && <Text>{String(adsResult.plain_english_summary || '')}</Text>}
                <CADetailsDisclosure
                  details={`RCM IGST: ${formatInr(String(rcmResult.rcm_igst_18 || '0'))} | TDS Check: ${String(adsResult?.tds_amount_inr || '0.00')}`}
                />
              </VStack>
            </Card>
          )}
        </VStack>
      </Dialog>

      {/* Helper 4: Start a new brand (Free Launch Helper) */}
      <Dialog
        isOpen={openHelper === 'launch'}
        onOpenChange={(open) => !open && onSelectHelper(null)}
        width={640}
        padding={5}>
        <VStack gap={4}>
          <DialogHeader
            title="Free Brand Launch Helper"
            onOpenChange={(open) => !open && onSelectHelper(null)}
          />
          <Stepper activeStep={launchStep} onStepClick={setLaunchStep}>
            <Step step={0} label="Udyam MSME" />
            <Step step={1} label="GST Checklist" />
            <Step step={2} label="Brand Name" />
          </Stepper>

          {launchStep === 0 && (
            <VStack gap={3}>
              <Text color="secondary">
                Registering on the free government Udyam portal saves 50% on trademark filing fees
                and protects you against delayed customer payments.
              </Text>
              <FormLayout>
                <Selector
                  label="What does your brand sell?"
                  options={LAUNCH_CATEGORIES}
                  value={launchCategory}
                  onChange={(v) => v && setLaunchCategory(v)}
                />
                <Selector
                  label="How are products made?"
                  options={[
                    {value: 'contract_job_work_own_design', label: 'My own brand / contract stitched'},
                    {value: 'in_house_manufacturing', label: 'I manufacture in-house'},
                    {value: 'pure_reselling_trading', label: 'I resell other brands'},
                  ]}
                  value={launchModel}
                  onChange={(v) => v && setLaunchModel(v)}
                />
              </FormLayout>
              <HStack gap={2}>
                <Button
                  label="Check best category"
                  variant="primary"
                  isLoading={isBusy}
                  onClick={() => void runLaunchStepCheck()}
                />
                <Button
                  label="Next: GST checklist"
                  variant="secondary"
                  onClick={() => setLaunchStep(1)}
                />
              </HStack>
              {udyamRes && (
                <Card padding={4} variant="muted">
                  <VStack gap={2}>
                    <Text>{String(udyamRes.plain_english_summary || '')}</Text>
                    <CADetailsDisclosure
                      details={`Estimated TM fee savings: ${formatInr(String(udyamRes.tm_fee_savings_inr || '0'))}`}
                    />
                  </VStack>
                </Card>
              )}
            </VStack>
          )}

          {launchStep === 1 && (
            <VStack gap={3}>
              <FormLayout>
                <Selector
                  label="Where is your business address?"
                  options={[
                    {value: 'rented', label: 'Rented office / home'},
                    {value: 'owned', label: 'Owned property'},
                    {value: 'consent_family', label: "Family member's home"},
                    {value: 'coworking_virtual', label: 'Coworking / virtual office'},
                  ]}
                  value={premisesType}
                  onChange={(v) => v && setPremisesType(v)}
                />
                <Switch
                  label="Do you ship orders outside your home state?"
                  value={shipsInterstate}
                  onChange={setShipsInterstate}
                />
              </FormLayout>
              <HStack gap={2}>
                <Button
                  label="Check documents needed"
                  variant="primary"
                  isLoading={isBusy}
                  onClick={() => void runLaunchStepCheck()}
                />
                <Button
                  label="Next: Brand name"
                  variant="secondary"
                  onClick={() => setLaunchStep(2)}
                />
              </HStack>
              {regRes && (
                <Card padding={4} variant="muted">
                  <VStack gap={2}>
                    <Text weight="semibold">
                      Readiness: {String(regRes.readiness_score_pct ?? 100)}%
                    </Text>
                    <Text>{String(regRes.plain_english_summary || '')}</Text>
                    <CADetailsDisclosure details={String(regRes.portal_compliance_note || '')} />
                  </VStack>
                </Card>
              )}
            </VStack>
          )}

          {launchStep === 2 && (
            <VStack gap={3}>
              <TextInput label="Brand name to check" value={tmBrand} onChange={setTmBrand} />
              <Button
                label="Check Trademark classes & fee"
                variant="primary"
                isLoading={isBusy}
                onClick={() => void runLaunchStepCheck()}
              />
              {tmRes && (
                <Card padding={4} variant="muted">
                  <VStack gap={2}>
                    <Text>{String(tmRes.plain_english_summary || '')}</Text>
                    <CADetailsDisclosure
                      details={`Estimated govt fee: ${formatInr(String(tmRes.total_govt_fee_inr || '0'))}`}
                    />
                  </VStack>
                </Card>
              )}
            </VStack>
          )}
        </VStack>
      </Dialog>

      {/* Helper 5: Schemes & Annual Paperwork */}
      <Dialog
        isOpen={openHelper === 'schemes_roc'}
        onOpenChange={(open) => !open && onSelectHelper(null)}
        width={620}
        padding={5}>
        <VStack gap={4}>
          <DialogHeader
            title="ROC Deadline Tracker & CA Audit Data Room"
            onOpenChange={(open) => !open && onSelectHelper(null)}
          />
          <Text color="secondary">
            Lemon tracks MCA/ROC deadlines, computes Sec 403 late-fee exposure, and packages your
            offline CA Audit Data Room. Lemon does not perform live MCA V3 portal filing — hand
            your verified ZIP to your CA or CS.
          </Text>
          {isBusy && <Text color="secondary">Checking your business profile…</Text>}
          {overviewRes && (
            <VStack gap={3}>
              <Text>{String(overviewRes.plain_english_summary || '')}</Text>
              <Divider />
              {rocRes ? (
                <VStack gap={2}>
                  <Heading level={4}>ROC Deadline Tracker & CA Audit Data Room</Heading>
                  <Text>{String(rocRes.plain_english_summary || '')}</Text>
                  <CADetailsDisclosure
                    details={`Annual form: ${String(rocRes.annual_return_form || 'N/A')} | Late fee exposure: ${formatInr(String(rocRes.total_accrued_late_fee_inr || '0'))}`}
                  />
                </VStack>
              ) : isCorporateEntity(profile.entity_type) ? (
                <Banner
                  status="info"
                  collapsible={false}
                  title="Yearly company deadlines are tracked in To-Do"
                  description="Real MCA / ROC filing dates depend on your AGM and DIR-3 KYC records. Review upcoming due dates in To-Do or download the Complete CA Audit Pack (.zip) for your CA or CS."
                />
              ) : (
                <Banner
                  status="info"
                  collapsible={false}
                  title="No MCA / ROC company filings needed"
                  description="Because your business is not a company or LLP, corporate annual paperwork is hidden for you."
                />
              )}
            </VStack>
          )}
          <HStack gap={2} wrap="wrap">
            <Button
              label="Download Complete CA Audit Pack (.zip)"
              variant="primary"
              isLoading={isAuditDownloading}
              onClick={() => void downloadAuditPackFromHelper()}
            />
          </HStack>
        </VStack>
      </Dialog>

      {/* Helper 6: Government Website Co-Pilot */}
      <Dialog
        isOpen={openHelper === 'portal_copilot'}
        onOpenChange={(open) => !open && onSelectHelper(null)}
        width={580}
        padding={5}>
        <VStack gap={3}>
          <DialogHeader
            title="Government Website Guide"
            onOpenChange={(open) => !open && onSelectHelper(null)}
          />
          <Suspense fallback={<RouteLoader label="Loading Browser Co-Pilot…" />}>
            <BrowserCopilotPanel profile={profile} />
          </Suspense>
        </VStack>
      </Dialog>

      {/* Helper 7: Multi-channel & scale tools */}
      <Dialog
        isOpen={openHelper === 'scale'}
        onOpenChange={(open) => !open && onSelectHelper(null)}
        width={580}
        padding={5}>
        <VStack gap={4}>
          <DialogHeader
            title="Multi-channel & high-growth tools"
            onOpenChange={(open) => !open && onSelectHelper(null)}
          />
          <Text color="secondary">
            Check marketplace payouts (Amazon, Flipkart, Blinkit, Zepto), 0.5% marketplace tax
            credits, warehouse registrations, and multi-branch GST splits.
          </Text>
          {isSampleMode ? (
            <Button
              label="Preview multi-channel reconciliation"
              variant="primary"
              isLoading={isBusy}
              onClick={() => void runMultiChannelSample()}
            />
          ) : (
            <Banner
              status="info"
              collapsible={false}
              title="Ready when you connect your marketplaces"
              description="Enable Amazon, Flipkart, Blinkit, or Zepto in Setup → Connected Accounts to reconcile real payout reports."
            />
          )}
          {scaleSummary && (
            <Card padding={4} variant="muted">
              <VStack gap={2}>
                <Text>{scaleSummary}</Text>
                <CADetailsDisclosure details={scaleCaDetails} />
              </VStack>
            </Card>
          )}
          <Divider />
          <Suspense fallback={<RouteLoader label="Loading HSN overrides…" />}>
            <HSNOverridesSection />
          </Suspense>
          <Divider />
          <Button
            label="Manage marketplaces & bank CSVs in Setup"
            variant="secondary"
            onClick={() => {
              showToast({
                body: 'You can enable marketplaces anytime under Setup → Connected Accounts.',
                type: 'info',
                uniqueID: 'scale-setup-tip',
              });
              onSelectHelper(null);
            }}
          />
        </VStack>
      </Dialog>
    </VStack>
  );
}
