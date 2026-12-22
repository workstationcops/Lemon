import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Divider} from '@astryxdesign/core/Divider';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Grid} from '@astryxdesign/core/Grid';
import {Icon} from '@astryxdesign/core/Icon';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Section} from '@astryxdesign/core/Section';
import {SegmentedControl, SegmentedControlItem} from '@astryxdesign/core/SegmentedControl';
import {HStack, StackItem, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {DocumentTextIcon} from '@heroicons/react/24/outline';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {
  apiGet,
  apiPost,
  downloadCompleteCAAuditPack,
  getOpeningCreditLedger,
  prepareMonthlyFiling,
  saveOpeningCreditLedger,
  triggerTextDownload,
} from '../lib/api';
import {
  addMoneyStrings,
  formatInr,
  getCurrentReturnPeriod,
  getTodayIsoDate,
  isCorporateEntity,
} from '../lib/constants';
import type {
  BrandProfile,
  FounderInboxResponse,
  NavDestination,
  UnifiedFilingPreparePayload,
  UnifiedFilingPrepareResponse,
  WorkspaceStateResponse,
} from '../lib/types';

interface MonthlyFilingTabProps {
  profile: BrandProfile;
  workspace: WorkspaceStateResponse;
  inbox: FounderInboxResponse;
  activeReturnPeriod: string;
  onChangeReturnPeriod: (period: string) => void;
  onJumpToNav: (dest: NavDestination) => void;
  onDropFiles: (files: File[]) => void;
}

interface ImsRecord {
  ims_id: string;
  supplier_gstin: string;
  supplier_name: string;
  invoice_no: string;
  invoice_date: string;
  doc_type: string;
  taxable_value: string;
  cgst: string;
  sgst: string;
  igst: string;
  books_matched: boolean;
  books_tax_expected?: string | null;
  sec_17_5_ineligible: boolean;
  action: 'accept' | 'reject' | 'pending' | 'no_action';
}

interface GspSampleBundle {
  taxpayer_gstin: string;
  brand_name: string;
  entity_type: string;
  return_period: string;
  as_of_date: string;
  aato_inr: string;
  auth_mode: 'dsc_class3' | 'evc_otp';
  outward_lines: Array<Record<string, unknown>>;
  late_adjustments: Array<Record<string, unknown>>;
  rcm_taxable_value: string;
  rcm_igst: string;
  ims_records: ImsRecord[];
}

interface StagedBannerState {
  status: 'success' | 'warning' | 'error' | 'info';
  title: string;
  description: string;
}

const MONTH_SHORT = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
];

function isValidReturnPeriod(value: string): boolean {
  return /^(0[1-9]|1[0-2])\d{4}$/.test(value);
}

function derivePeriodFromIsoDate(value: string | null | undefined): string | null {
  if (!value) {
    return null;
  }
  const match = /^(\d{4})-(\d{2})/.exec(value.trim());
  if (!match) {
    return null;
  }
  const candidate = `${match[2]}${match[1]}`;
  return isValidReturnPeriod(candidate) ? candidate : null;
}

function formatReturnPeriodLabel(period: string): string {
  if (!isValidReturnPeriod(period)) {
    return '';
  }
  const monthIdx = Number.parseInt(period.slice(0, 2), 10) - 1;
  const year = period.slice(2);
  return `${MONTH_SHORT[monthIdx] ?? ''} ${year}`;
}

function normalizeNonNegativeMoney(raw: string): string | null {
  const cleaned = raw.replace(/[₹,\s]/g, '');
  if (cleaned === '') {
    return '0.00';
  }
  if (!/^\d+(\.\d{1,2})?$/.test(cleaned)) {
    return null;
  }
  const [whole, frac = ''] = cleaned.split('.');
  const normalizedWhole = whole.replace(/^0+(?=\d)/, '');
  return `${normalizedWhole}.${frac.padEnd(2, '0')}`;
}

function moneyFieldStatus(raw: string): {type: 'error'; message: string} | undefined {
  if (raw.trim() !== '' && normalizeNonNegativeMoney(raw) === null) {
    return {type: 'error', message: 'Enter a valid amount, e.g. 500.00'};
  }
  return undefined;
}

function deriveDefaultReturnPeriod(
  isSampleMode: boolean,
  bundle: GspSampleBundle | null,
  workspace: WorkspaceStateResponse,
): string {
  if (isSampleMode) {
    const samplePeriod = bundle?.return_period;
    return samplePeriod && isValidReturnPeriod(samplePeriod)
      ? samplePeriod
      : getCurrentReturnPeriod();
  }
  const candidates: Array<string | null | undefined> = [
    workspace.latest_sales_recon?.return_period,
    workspace.latest_gstr2b_recon?.return_period,
    derivePeriodFromIsoDate(workspace.latest_sales_recon?.recon_date),
  ];
  for (const candidate of candidates) {
    if (candidate && isValidReturnPeriod(candidate)) {
      return candidate;
    }
  }
  const invoiceDates = [...workspace.verified_bills, ...workspace.pending_bills]
    .map((bill) => bill.result.invoice_date || bill.draft.invoice_date || '')
    .filter((iso) => /^\d{4}-\d{2}-\d{2}/.test(iso))
    .sort();
  if (invoiceDates.length > 0) {
    const derived = derivePeriodFromIsoDate(invoiceDates[invoiceDates.length - 1]);
    if (derived) {
      return derived;
    }
  }
  return getCurrentReturnPeriod();
}

function buildWorkspaceImsRecords(workspace: WorkspaceStateResponse): ImsRecord[] {
  const fallbackDate = getTodayIsoDate();
  return [...workspace.verified_bills, ...workspace.pending_bills]
    .filter((b) => !b.result.is_rcm && Boolean(b.result.vendor_gstin?.trim()))
    .map((b) => ({
      ims_id: b.bill_id,
      supplier_gstin: b.result.vendor_gstin,
      supplier_name: b.result.vendor_name || b.draft.vendor_name || b.result.vendor_gstin,
      invoice_no: b.result.invoice_no || b.draft.invoice_no || b.bill_id,
      invoice_date: b.result.invoice_date || b.draft.invoice_date || fallbackDate,
      doc_type: 'b2b_invoice',
      taxable_value: b.result.taxable_value || '0.00',
      cgst: b.result.cgst || '0.00',
      sgst: b.result.sgst || '0.00',
      igst: b.result.igst || '0.00',
      books_matched: b.result.safe_end_state === 'auto_verified',
      books_tax_expected: null,
      sec_17_5_ineligible: b.result.sec_17_5_blocked,
      action: b.result.sec_17_5_blocked
        ? 'reject'
        : b.result.safe_end_state === 'auto_verified'
          ? 'accept'
          : 'pending',
    }));
}

function buildCaDetails(filing: UnifiedFilingPrepareResponse): string {
  const parts: string[] = [];
  if (filing.plain_english_summary) {
    parts.push(filing.plain_english_summary);
  }
  const resultSummary = filing.result?.plain_english_summary;
  if (resultSummary && resultSummary !== filing.plain_english_summary) {
    parts.push(resultSummary);
  }
  const authGuidance = filing.result?.auth_routing?.plain_english_guidance;
  if (authGuidance) {
    parts.push(`Signing guidance: ${authGuidance}`);
  }
  const sources = filing.compiled_sources;
  if (sources) {
    parts.push(
      `Compiled sources — sales run: ${sources.sales_run_id || 'none'}, GSTR-2B run: ${
        sources.gstr2b_run_id || 'none'
      }, purchase bills: ${sources.purchase_bills_count} (RCM bills: ${sources.rcm_bills_count}).`,
    );
  }
  const validation = filing.schema_validation;
  if (validation) {
    const gstr1Status = validation.gstr1_valid
      ? 'valid'
      : `invalid (${validation.gstr1_errors.join('; ') || 'schema error'})`;
    const gstr3bStatus = validation.gstr3b_valid
      ? 'valid'
      : `invalid (${validation.gstr3b_errors.join('; ') || 'schema error'})`;
    parts.push(
      `Official schema check — GSTR-1: ${gstr1Status}; GSTR-3B: ${gstr3bStatus}.`,
    );
  }
  if (filing.warnings && filing.warnings.length > 0) {
    parts.push(`Warnings: ${filing.warnings.join(' · ')}`);
  }
  if (filing.exceptions && filing.exceptions.length > 0) {
    const exceptionText = filing.exceptions
      .map((item) => {
        const code = item.code || 'ISSUE';
        const narration = item.narration || '';
        const diff = item.amount_diff ? ` [difference ₹${item.amount_diff}]` : '';
        return `${code}: ${narration}${diff}`;
      })
      .join(' | ');
    parts.push(`Review exceptions — ${exceptionText}`);
  }
  return parts.join(' ');
}

export function MonthlyFilingTab({
  profile,
  workspace,
  inbox,
  activeReturnPeriod: globalReturnPeriod,
  onChangeReturnPeriod,
  onJumpToNav,
  onDropFiles,
}: MonthlyFilingTabProps) {
  const showToast = useToast();
  const fileRef = useRef<HTMLInputElement | null>(null);
  const periodTouchedRef = useRef(false);
  const [activeStep, setActiveStep] = useState(0);
  const [step1Summary, setStep1Summary] = useState('');
  const [step2Summary, setStep2Summary] = useState('');
  const [bundle, setBundle] = useState<GspSampleBundle | null>(null);
  const [imsRecords, setImsRecords] = useState<ImsRecord[]>([]);
  const [hasImsOverrides, setHasImsOverrides] = useState(false);
  const [imsSummary, setImsSummary] = useState<{
    recomputed_2b_net_itc?: string;
    held_pending_itc?: string;
    table_4d1_ineligible_itc?: string;
    plain_english_summary?: string;
  } | null>(null);
  const [compiledFiling, setCompiledFiling] = useState<UnifiedFilingPrepareResponse | null>(
    null,
  );
  const [stagedBanner, setStagedBanner] = useState<StagedBannerState | null>(null);
  const [confirmStage, setConfirmStage] = useState(false);
  const [nilReturnConfirmed, setNilReturnConfirmed] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [isOpeningSaving, setIsOpeningSaving] = useState(false);
  const [openingIgst, setOpeningIgst] = useState('0.00');
  const [openingCgst, setOpeningCgst] = useState('0.00');
  const [openingSgst, setOpeningSgst] = useState('0.00');
  const [openingLedgerDirty, setOpeningLedgerDirty] = useState(false);
  const [selectedPeriod, setSelectedPeriod] = useState(() =>
    isValidReturnPeriod(globalReturnPeriod)
      ? globalReturnPeriod
      : deriveDefaultReturnPeriod(workspace.seeded, null, workspace),
  );

  const isSampleMode = workspace.seeded;
  const isCorp = isCorporateEntity(profile.entity_type);
  const authMode: 'dsc_class3' | 'evc_otp' = isCorp ? 'dsc_class3' : 'evc_otp';
  const activeGstin = isSampleMode
    ? profile.brand_gstin || bundle?.taxpayer_gstin || '27AABCL1234C1Z4'
    : profile.brand_gstin.trim();
  const activeReturnPeriod = selectedPeriod.trim();
  const periodIsValid = isValidReturnPeriod(activeReturnPeriod);
  const periodLabel = formatReturnPeriodLabel(activeReturnPeriod);
  const activeAsOfDate = bundle?.as_of_date || getTodayIsoDate();
  const hasActivity =
    workspace.total_bills > 0 ||
    workspace.latest_sales_recon !== null ||
    workspace.latest_gstr2b_recon !== null;

  const derivedDefaultPeriod = deriveDefaultReturnPeriod(isSampleMode, bundle, workspace);
  useEffect(() => {
    if (isValidReturnPeriod(globalReturnPeriod)) {
      setSelectedPeriod(globalReturnPeriod);
      return;
    }
    if (!periodTouchedRef.current) {
      setSelectedPeriod(derivedDefaultPeriod);
    }
  }, [globalReturnPeriod, derivedDefaultPeriod]);

  useEffect(() => {
    setCompiledFiling(null);
    setStagedBanner(null);
    setNilReturnConfirmed(false);
  }, [activeReturnPeriod]);

  useEffect(() => {
    periodTouchedRef.current = false;
    setSelectedPeriod(
      isValidReturnPeriod(globalReturnPeriod)
        ? globalReturnPeriod
        : deriveDefaultReturnPeriod(workspace.seeded, null, workspace),
    );
    setImsSummary(null);
    setCompiledFiling(null);
    setStagedBanner(null);
    setStep1Summary('');
    setStep2Summary('');
    setConfirmStage(false);
    setHasImsOverrides(false);
    setActiveStep(0);
    if (workspace.seeded) {
      let cancelled = false;
      void (async () => {
        const res = await apiGet<GspSampleBundle>('/api/v1/gsp/sample-bundle');
        if (!cancelled && res.ok && res.data.ims_records) {
          setBundle(res.data);
          setImsRecords(res.data.ims_records);
        }
      })();
      return () => {
        cancelled = true;
      };
    }
    setBundle(null);
    setImsRecords(buildWorkspaceImsRecords(workspace));
  }, [workspace.seeded, workspace.verified_bills, workspace.pending_bills]);

  useEffect(() => {
    if (!isValidReturnPeriod(activeReturnPeriod)) {
      return;
    }
    let cancelled = false;
    setOpeningIgst('0.00');
    setOpeningCgst('0.00');
    setOpeningSgst('0.00');
    setOpeningLedgerDirty(false);
    void (async () => {
      const res = await getOpeningCreditLedger(
        activeReturnPeriod,
        profile.brand_id || undefined,
      );
      if (cancelled || !res.ok || !res.data) {
        return;
      }
      setOpeningIgst(res.data.opening_itc_igst || '0.00');
      setOpeningCgst(res.data.opening_itc_cgst || '0.00');
      setOpeningSgst(res.data.opening_itc_sgst || '0.00');
      setOpeningLedgerDirty(false);
    })();
    return () => {
      cancelled = true;
    };
  }, [activeReturnPeriod, profile.brand_id, workspace.seeded]);

  const periodStatus = periodIsValid
    ? undefined
    : {
        type: 'error' as const,
        message: `Use MMYYYY, for example ${getCurrentReturnPeriod()}`,
      };

  const schemaGstr1Valid =
    compiledFiling?.schema_validation?.gstr1_valid ?? compiledFiling?.gstr1_valid ?? false;
  const schemaGstr3bValid =
    compiledFiling?.schema_validation?.gstr3b_valid ?? compiledFiling?.gstr3b_valid ?? false;
  const isBlocked = Boolean(
    compiledFiling &&
      (compiledFiling.safe_end_state === 'hard_integrity_block' ||
        !schemaGstr1Valid ||
        !schemaGstr3bValid),
  );
  const ordersTotalCount = compiledFiling?.orders_total_count ?? 0;
  const ordersIncludedCount = compiledFiling?.orders_included_count ?? 0;
  const ordersExcludedReasons = compiledFiling?.orders_excluded_reasons ?? [];
  const excludedBillNotes = compiledFiling?.excluded_bill_notes ?? [];
  const hasZeroOrders = Boolean(compiledFiling) && ordersTotalCount === 0;
  const hasOpenFilingItems = Boolean(
    (compiledFiling?.warnings?.length ?? 0) > 0 ||
      (compiledFiling?.exceptions?.length ?? 0) > 0 ||
      ordersExcludedReasons.length > 0 ||
      excludedBillNotes.length > 0,
  );
  const isCleanVerified = Boolean(
    compiledFiling &&
      !isBlocked &&
      compiledFiling.safe_end_state === 'auto_verified' &&
      !hasZeroOrders &&
      !hasOpenFilingItems &&
      schemaGstr1Valid &&
      schemaGstr3bValid,
  );
  const utilization = compiledFiling?.result?.gstr3b_utilization;
  const openingApplied = compiledFiling?.opening_credit_ledger ?? {
    igst: '0.00',
    cgst: '0.00',
    sgst: '0.00',
  };

  function validateOpeningLedgerInputs(): {igst: string; cgst: string; sgst: string} | null {
    const igst = normalizeNonNegativeMoney(openingIgst);
    const cgst = normalizeNonNegativeMoney(openingCgst);
    const sgst = normalizeNonNegativeMoney(openingSgst);
    if (igst === null || cgst === null || sgst === null) {
      return null;
    }
    return {igst, cgst, sgst};
  }

  function makePreparePayload(opts: {
    sendOpening: boolean;
    persistOpening: boolean;
    normalizedOpening: {igst: string; cgst: string; sgst: string} | null;
  }): UnifiedFilingPreparePayload {
    const payload: UnifiedFilingPreparePayload = {
      company_id: profile.brand_id || undefined,
      as_of_date: activeAsOfDate,
      auth_mode: authMode,
    };
    if (hasImsOverrides && imsRecords.length > 0) {
      payload.ims_records = imsRecords as unknown as Array<Record<string, unknown>>;
    }
    if (opts.sendOpening && opts.normalizedOpening) {
      payload.opening_itc_igst = opts.normalizedOpening.igst;
      payload.opening_itc_cgst = opts.normalizedOpening.cgst;
      payload.opening_itc_sgst = opts.normalizedOpening.sgst;
    }
    if (opts.persistOpening) {
      payload.persist_opening_itc = true;
    }
    payload.nil_return_confirmed = nilReturnConfirmed;
    return payload;
  }

  async function runPrepare(opts: {
    sendOpening: boolean;
    persistOpening: boolean;
    normalizedOpening: {igst: string; cgst: string; sgst: string} | null;
    syncOpening: boolean;
  }): Promise<UnifiedFilingPrepareResponse | null> {
    if (!isValidReturnPeriod(activeReturnPeriod)) {
      showToast({
        body: `Enter a valid return period in MMYYYY format (for example ${getCurrentReturnPeriod()}).`,
        type: 'error',
        uniqueID: 'filing-period-invalid',
      });
      return null;
    }
    const res = await prepareMonthlyFiling(activeReturnPeriod, makePreparePayload(opts));
    const raw = res.data;
    if (!raw || typeof raw !== 'object' || Object.keys(raw).length === 0) {
      showToast({
        body: res.error || 'Could not prepare your GST filing.',
        type: 'error',
        uniqueID: 'filing-prepare-err',
      });
      return null;
    }
    const normalized: UnifiedFilingPrepareResponse = {
      ...raw,
      safe_end_state: raw.safe_end_state || res.safeEndState,
      gstr1_valid: raw.gstr1_valid ?? raw.schema_validation?.gstr1_valid,
      gstr3b_valid: raw.gstr3b_valid ?? raw.schema_validation?.gstr3b_valid,
    };
    setCompiledFiling(normalized);
    if (opts.syncOpening && normalized.opening_credit_ledger) {
      setOpeningIgst(normalized.opening_credit_ledger.igst || '0.00');
      setOpeningCgst(normalized.opening_credit_ledger.cgst || '0.00');
      setOpeningSgst(normalized.opening_credit_ledger.sgst || '0.00');
      setOpeningLedgerDirty(false);
    }
    return normalized;
  }

  async function recomputeIms(records: ImsRecord[]) {
    if (!activeGstin || records.length === 0) {
      setImsSummary(null);
      return null;
    }
    setIsLoading(true);
    const res = await apiPost<{
      recomputed_2b_net_itc?: string;
      held_pending_itc?: string;
      table_4d1_ineligible_itc?: string;
      plain_english_summary?: string;
    }>('/api/v1/gsp/ims/recompute', {
      recipient_gstin: activeGstin,
      return_period: activeReturnPeriod,
      as_of_date: activeAsOfDate,
      records,
    });
    setIsLoading(false);
    setImsSummary(res.data);
    return res.data;
  }

  async function goToStep2() {
    setStep1Summary(
      hasActivity || isSampleMode
        ? `${workspace.auto_verified_bills_count} of ${workspace.total_bills} bills ready · ${
            workspace.books_balanced ? 'Books balanced' : 'Check needed'
          }`
        : 'No activity added yet (Nil return preview)',
    );
    if ((isSampleMode || hasImsOverrides) && imsRecords.length > 0 && activeGstin && periodIsValid) {
      await recomputeIms(imsRecords);
    } else {
      setImsSummary(null);
    }
    setActiveStep(1);
  }

  async function goToStep3() {
    if (!periodIsValid) {
      showToast({
        body: `Enter a valid return period in MMYYYY format (for example ${getCurrentReturnPeriod()}).`,
        type: 'error',
        uniqueID: 'filing-period-invalid',
      });
      return;
    }
    if (!isSampleMode && !activeGstin) {
      setStep2Summary(`${imsRecords.length} supplier bill(s)`);
      setCompiledFiling(null);
      setActiveStep(2);
      return;
    }
    let normalizedOpening: {igst: string; cgst: string; sgst: string} | null = null;
    if (openingLedgerDirty) {
      normalizedOpening = validateOpeningLedgerInputs();
      if (!normalizedOpening) {
        setActiveStep(2);
        showToast({
          body: 'Check the opening GST credit amounts — use numbers up to 2 decimals.',
          type: 'error',
          uniqueID: 'filing-opening-invalid',
        });
        return;
      }
    }
    if (isSampleMode || hasImsOverrides) {
      const ims =
        imsRecords.length > 0 && activeGstin ? await recomputeIms(imsRecords) : null;
      setStep2Summary(
        ims
          ? `${formatInr(ims.recomputed_2b_net_itc)} safe credit confirmed`
          : `${imsRecords.length} supplier bill(s)`,
      );
    } else {
      const uploaded2b = workspace.latest_gstr2b_recon;
      if (
        uploaded2b &&
        (!uploaded2b.return_period || uploaded2b.return_period === activeReturnPeriod)
      ) {
        setStep2Summary(
          `${formatInr(uploaded2b.safe_claimable_itc_table_4a5)} credit from uploaded GSTR-2B`,
        );
      } else {
        setStep2Summary(
          imsRecords.length > 0
            ? `${imsRecords.length} purchase bill(s) · GSTR-2B not uploaded`
            : 'No supplier bills',
        );
      }
    }
    setIsLoading(true);
    const prepared = await runPrepare({
      sendOpening: openingLedgerDirty,
      persistOpening: openingLedgerDirty,
      normalizedOpening,
      syncOpening: true,
    });
    setIsLoading(false);
    if (!prepared) {
      setActiveStep(2);
      return;
    }
    setActiveStep(2);
  }

  async function saveAndRecalculateOpeningLedger() {
    if (!periodIsValid) {
      showToast({
        body: `Enter a valid return period in MMYYYY format (for example ${getCurrentReturnPeriod()}).`,
        type: 'error',
        uniqueID: 'filing-period-invalid',
      });
      return;
    }
    const normalized = validateOpeningLedgerInputs();
    if (!normalized) {
      showToast({
        body: 'Enter valid non-negative opening credit amounts (up to 2 decimals).',
        type: 'error',
        uniqueID: 'opening-ledger-invalid',
      });
      return;
    }
    setIsOpeningSaving(true);
    const saveRes = await saveOpeningCreditLedger(activeReturnPeriod, {
      company_id: profile.brand_id || undefined,
      opening_itc_igst: normalized.igst,
      opening_itc_cgst: normalized.cgst,
      opening_itc_sgst: normalized.sgst,
    });
    if (!saveRes.ok) {
      setIsOpeningSaving(false);
      showToast({
        body: saveRes.error || 'Could not save opening credit ledger.',
        type: 'error',
        uniqueID: 'opening-ledger-save-err',
      });
      return;
    }
    setOpeningIgst(normalized.igst);
    setOpeningCgst(normalized.cgst);
    setOpeningSgst(normalized.sgst);
    setOpeningLedgerDirty(false);
    if (!isSampleMode && !activeGstin) {
      setIsOpeningSaving(false);
      showToast({
        body: 'Opening GST credit saved. Add your 15-digit GSTIN in Setup to calculate GSTR-3B.',
        type: 'info',
        uniqueID: 'opening-ledger-saved',
      });
      return;
    }
    setIsLoading(true);
    const prepared = await runPrepare({
      sendOpening: false,
      persistOpening: false,
      normalizedOpening: null,
      syncOpening: true,
    });
    setIsLoading(false);
    setIsOpeningSaving(false);
    if (prepared) {
      setStagedBanner(null);
      showToast({
        body: 'Opening GST credit saved. Cash tax and GSTR-3B recalculated.',
        type: 'info',
        uniqueID: 'opening-ledger-saved',
      });
    }
  }

  async function confirmAndPrepareFiling() {
    if (!periodIsValid) {
      showToast({
        body: `Enter a valid return period in MMYYYY format (for example ${getCurrentReturnPeriod()}).`,
        type: 'error',
        uniqueID: 'filing-period-invalid',
      });
      return;
    }
    if (!isSampleMode && !activeGstin) {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup → Business Details before preparing a GST return.',
        type: 'error',
        uniqueID: 'gsp-gstin-required',
      });
      return;
    }
    if (!confirmStage) {
      showToast({
        body: 'Tick the confirmation box before preparing your GST return.',
        type: 'error',
        uniqueID: 'gsp-confirm-err',
      });
      return;
    }
    let normalizedOpening: {igst: string; cgst: string; sgst: string} | null = null;
    if (openingLedgerDirty) {
      normalizedOpening = validateOpeningLedgerInputs();
      if (!normalizedOpening) {
        showToast({
          body: 'Check the opening GST credit amounts — use numbers up to 2 decimals.',
          type: 'error',
          uniqueID: 'filing-opening-invalid',
        });
        return;
      }
    }
    setIsLoading(true);
    const prepared = await runPrepare({
      sendOpening: openingLedgerDirty,
      persistOpening: openingLedgerDirty,
      normalizedOpening,
      syncOpening: true,
    });
    setIsLoading(false);
    if (!prepared) {
      setStagedBanner({
        status: 'error',
        title: 'Could not prepare the GST files',
        description: 'Please check your saved sales, bills, and return period and try again.',
      });
      return;
    }
    const gstr1Ok =
      Boolean(prepared.gstr1_valid ?? prepared.schema_validation?.gstr1_valid);
    const gstr3bOk =
      Boolean(prepared.gstr3b_valid ?? prepared.schema_validation?.gstr3b_valid);
    const blockedNow = prepared.safe_end_state === 'hard_integrity_block' || !gstr1Ok || !gstr3bOk;
    const preparedOrdersTotal = prepared.orders_total_count ?? 0;
    const preparedHasOpenItems =
      (prepared.warnings?.length ?? 0) > 0 ||
      (prepared.exceptions?.length ?? 0) > 0 ||
      (prepared.orders_excluded_reasons?.length ?? 0) > 0 ||
      (prepared.excluded_bill_notes?.length ?? 0) > 0;
    const reviewNow =
      prepared.safe_end_state !== 'auto_verified' ||
      preparedOrdersTotal === 0 ||
      preparedHasOpenItems;
    if (blockedNow) {
      setStagedBanner({
        status: 'error',
        title: 'Blocked — fix the issue before filing',
        description: `${
          prepared.plain_english_summary ||
          prepared.result?.plain_english_summary ||
          prepared.error ||
          'Lemon found a blocking issue in your GST figures.'
        }`,
      });
    } else if (reviewNow) {
      setStagedBanner({
        status: 'warning',
        title: 'Draft prepared — review items before filing',
        description: `${
          prepared.plain_english_summary ||
          prepared.result?.plain_english_summary ||
          `${prepared.exceptions?.length ?? 0} item(s) need your review before filing.`
        }`,
      });
    } else {
      setStagedBanner({
        status: 'success',
        title: 'Official GSTN GSTR-1 & GSTR-3B files verified and ready to download',
        description: `Both offline JSON files for ${
          periodLabel || activeReturnPeriod
        } passed schema validation. Upload them on gst.gov.in, or send them to your CA.`,
      });
    }
    showToast({
      body: blockedNow
        ? 'Blocked — review the noted issue before downloading GST files.'
        : reviewNow
          ? 'Draft prepared — review the notes before filing.'
          : 'GST files verified and ready to download.',
      type: blockedNow ? 'error' : 'info',
      uniqueID: 'filing-confirmed',
    });
  }

  function downloadOfficialJson(kind: 'gstr1' | 'gstr3b') {
    if (!compiledFiling) {
      showToast({
        body: 'Prepare your GST filing first.',
        type: 'error',
        uniqueID: 'filing-download-missing',
      });
      return;
    }
    const isGstr1 = kind === 'gstr1';
    const content = isGstr1
      ? compiledFiling.gstr1_offline_json_text
      : compiledFiling.gstr3b_offline_json_text;
    const valid = isGstr1
      ? Boolean(compiledFiling.gstr1_valid ?? compiledFiling.schema_validation?.gstr1_valid)
      : Boolean(compiledFiling.gstr3b_valid ?? compiledFiling.schema_validation?.gstr3b_valid);
    if (!content || !valid || isBlocked) {
      showToast({
        body: 'Fix the blocking issue before downloading official GST files.',
        type: 'error',
        uniqueID: 'filing-download-blocked',
      });
      return;
    }
    const filename = isGstr1
      ? `lemon_gstr1_offline_${activeReturnPeriod}.json`
      : `lemon_gstr3b_offline_${activeReturnPeriod}.json`;
    triggerTextDownload(filename, content, 'application/json');
    showToast({
      body: `Downloaded ${filename}.`,
      type: 'info',
      uniqueID: 'filing-download-ok',
    });
  }

  async function downloadCompleteAuditPack() {
    if (!periodIsValid) {
      showToast({
        body: `Enter a valid return period in MMYYYY format (for example ${getCurrentReturnPeriod()}).`,
        type: 'error',
        uniqueID: 'filing-audit-period-invalid',
      });
      return;
    }
    if (!isSampleMode && !activeGstin) {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup → Your Business first.',
        type: 'error',
        uniqueID: 'filing-audit-gstin-err',
      });
      return;
    }
    setIsLoading(true);
    const res = await downloadCompleteCAAuditPack(
      activeReturnPeriod,
      profile.brand_id || undefined,
    );
    setIsLoading(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not build the Complete CA Audit Pack ZIP.',
        type: 'error',
        uniqueID: 'filing-audit-pack-err',
      });
      return;
    }
    showToast({
      body: `Downloaded ${res.filename} (${res.filesCount} files, SHA-256 ${res.sha256.slice(0, 12)}...).`,
      type: 'info',
      uniqueID: 'filing-audit-pack-ok',
    });
  }

  async function downloadCAPack(format: 'tally_xml' | 'zoho_csv' | 'gstr2b_csv') {
    if (!isSampleMode && !activeGstin && format === 'gstr2b_csv') {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup → Business Details first.',
        type: 'error',
        uniqueID: 'filing-ca-gstin-err',
      });
      return;
    }
    if (!periodIsValid) {
      showToast({
        body: `Enter a valid return period in MMYYYY format (for example ${getCurrentReturnPeriod()}).`,
        type: 'error',
        uniqueID: 'filing-period-invalid',
      });
      return;
    }
    const res = await apiPost<{filename?: string; content?: string; mime_type?: string; error?: string}>(
      '/api/v1/export/ca-pack',
      {
        export_format: format,
        use_workspace_books: true,
        company_name: profile.brand_name,
        brand_state: profile.brand_state,
        brand_gstin: activeGstin,
        return_period: activeReturnPeriod,
      },
    );
    if (!res.ok || !res.data.content) {
      showToast({
        body: res.error || 'Could not generate CA file. Verify any pending bills first.',
        type: 'error',
        uniqueID: 'filing-ca-err',
      });
      return;
    }
    triggerTextDownload(
      res.data.filename || `lemon_${format}.txt`,
      res.data.content,
      res.data.mime_type || 'text/plain',
    );
    showToast({body: `Downloaded ${res.data.filename}.`, type: 'info', uniqueID: 'filing-ca-ok'});
  }

  const salesCompiledLabel = `${compiledFiling?.outward_lines_count ?? 0} invoice line(s)${
    (compiledFiling?.credit_notes_count ?? 0) > 0
      ? ` + ${compiledFiling?.credit_notes_count} credit note(s)`
      : ''
  }`;

  return (
    <VStack gap={5} maxWidth={800}>
      <input
        ref={fileRef}
        type="file"
        accept=".pdf,.png,.jpg,.jpeg,.webp,.txt,.csv,.json"
        hidden
        onChange={(e) => {
          const list = e.target.files ? Array.from(e.target.files) : [];
          if (list.length > 0) {
            onDropFiles(list);
          }
          e.target.value = '';
        }}
      />
      <VStack gap={1}>
        <Heading level={2}>Close this month &amp; file GST</Heading>
        <Text color="secondary">
          Three quiet steps from messy bills to a clean GST filing or CA handoff.
        </Text>
      </VStack>

      <Stepper
        activeStep={activeStep}
        orientation="vertical"
        label="Monthly GST filing steps"
        density="compact"
        onStepClick={(idx) => {
          if (idx <= activeStep) {
            setActiveStep(idx);
          }
        }}>
        <Step
          step={0}
          label="1. Check sales & bills"
          isDisabled={0 > activeStep}
          endContent={
            step1Summary ? (
              <StackItem size="fill">
                <HStack gap={3} hAlign="end" vAlign="center">
                  <Text type="supporting" color="secondary">
                    {step1Summary}
                  </Text>
                  <Text type="supporting" color="accent" weight="medium">
                    Edit
                  </Text>
                </HStack>
              </StackItem>
            ) : undefined
          }>
          {activeStep === 0 && (
            <VStack gap={4} paddingBlockEnd={2}>
              {inbox.snapshot.pending_count > 0 ? (
                <Banner
                  status="warning"
                  collapsible={false}
                  title={`${inbox.snapshot.pending_count} item(s) still waiting in To-Do`}
                  description="You can preview filing now, or clear those To-Do items first for the cleanest numbers."
                  endContent={
                    <Button
                      label="Go to To-Do"
                      variant="secondary"
                      size="sm"
                      onClick={() => onJumpToNav('todo')}
                    />
                  }
                />
              ) : !isSampleMode && !hasActivity ? (
                <Banner
                  status="info"
                  collapsible={false}
                  title="No sales or purchase bills added yet"
                  description="Upload your bills or GSTR-2B file first, or continue if you had zero activity this month (Nil return)."
                />
              ) : (
                <Banner
                  status="success"
                  collapsible={false}
                  title="Your books are balanced and ready"
                  description={`Total verified GST credit: ${formatInr(
                    inbox.snapshot.bills_credit_safe_inr,
                  )}.`}
                />
              )}

              <Section variant="muted" padding={4}>
                <VStack gap={2}>
                  <Text weight="medium">Return period</Text>
                  <HStack gap={3} vAlign="end" wrap="wrap">
                    <TextInput
                      label="Return period (MMYYYY)"
                      inputMode="numeric"
                      value={selectedPeriod}
                      status={periodStatus}
                      onChange={(value) => {
                        periodTouchedRef.current = true;
                        const cleaned = value.trim();
                        setSelectedPeriod(cleaned);
                        if (isValidReturnPeriod(cleaned)) {
                          onChangeReturnPeriod(cleaned);
                        }
                      }}
                    />
                    {periodLabel && (
                      <Text type="supporting" color="secondary">
                        Filing month: {periodLabel}
                      </Text>
                    )}
                  </HStack>
                </VStack>
              </Section>

              <HStack gap={2} wrap="wrap">
                {!isSampleMode && !hasActivity && (
                  <Button
                    label="Upload bills or GSTR-2B"
                    variant="secondary"
                    onClick={() => fileRef.current?.click()}
                  />
                )}
                <Button
                  label="Continue to supplier bills"
                  variant="primary"
                  isLoading={isLoading}
                  isDisabled={!periodIsValid}
                  onClick={() => void goToStep2()}
                />
              </HStack>
            </VStack>
          )}
        </Step>

        <Step
          step={1}
          label="2. Review supplier bills (before the 14th)"
          isDisabled={1 > activeStep}
          endContent={
            step2Summary ? (
              <StackItem size="fill">
                <HStack gap={3} hAlign="end" vAlign="center">
                  <Text type="supporting" color="secondary">
                    {step2Summary}
                  </Text>
                  <Text type="supporting" color="accent" weight="medium">
                    Edit
                  </Text>
                </HStack>
              </StackItem>
            ) : undefined
          }>
          {activeStep === 1 && (
            <VStack gap={4} paddingBlockEnd={2}>
              {imsRecords.length === 0 ? (
                <VStack gap={4}>
                  {workspace.latest_gstr2b_recon && (
                    <Banner
                      status="info"
                      collapsible={false}
                      title={`GSTR-2B summary loaded (${workspace.latest_gstr2b_recon.return_period})`}
                      description={workspace.latest_gstr2b_recon.plain_english_summary}
                    />
                  )}
                  <EmptyState
                    title="No supplier bills to review yet"
                    description="Lemon only shows invoices from your own business here — never sample data. Upload your supplier bills or GSTR-2B file, or continue with zero bills for a Nil return."
                    icon={<Icon icon={DocumentTextIcon} size="lg" />}
                    isCompact
                    actions={
                      <HStack gap={2} wrap="wrap">
                        <Button
                          label="Upload bills or GSTR-2B"
                          variant="secondary"
                          onClick={() => fileRef.current?.click()}
                        />
                        <Button
                          label="Continue to return & CA export"
                          variant="primary"
                          isLoading={isLoading}
                          isDisabled={!periodIsValid}
                          onClick={() => void goToStep3()}
                        />
                      </HStack>
                    }
                  />
                </VStack>
              ) : (
                <VStack gap={4}>
                  {!isSampleMode && imsRecords.length > 0 && workspace.latest_gstr2b_recon && (
                    <Banner
                      status="info"
                      collapsible={false}
                      title={`Uploaded GSTR-2B loaded (${workspace.latest_gstr2b_recon.return_period})`}
                      description={`Lemon uses your uploaded GSTR-2B file (${workspace.latest_gstr2b_recon.return_period}) automatically unless you change an invoice action below.`}
                      endContent={
                        hasImsOverrides ? (
                          <Button
                            label="Use uploaded GSTR-2B"
                            variant="secondary"
                            size="sm"
                            onClick={() => {
                              setHasImsOverrides(false);
                              setImsSummary(null);
                            }}
                          />
                        ) : undefined
                      }
                    />
                  )}
                  <Text color="secondary">
                    Choose what to do with each supplier invoice for your GST return. Holding or
                    rejecting mismatched bills keeps notices away.
                  </Text>

                  <List density="balanced" hasDividers edge="flush">
                    {imsRecords.map((rec, idx) => (
                      <ListItem
                        key={rec.ims_id}
                        label={rec.supplier_name || rec.supplier_gstin}
                        description={
                          <Text type="supporting" color="secondary">
                            {rec.invoice_no} · Tax{' '}
                            {formatInr(addMoneyStrings([rec.cgst, rec.sgst, rec.igst]))}
                            {rec.sec_17_5_ineligible ? ' · Meal/personal tax (blocked)' : ''}
                            {!rec.books_matched ? ' · Needs check' : ''}
                          </Text>
                        }
                        endContent={
                          <SegmentedControl
                            label={`Action for ${rec.invoice_no}`}
                            size="sm"
                            value={rec.action}
                            onChange={(val) => {
                              setHasImsOverrides(true);
                              const next = imsRecords.map((item, i) =>
                                i === idx ? {...item, action: val as ImsRecord['action']} : item,
                              );
                              setImsRecords(next);
                              void recomputeIms(next);
                            }}>
                            <SegmentedControlItem value="accept" label="Accept" />
                            <SegmentedControlItem value="pending" label="Hold" />
                            <SegmentedControlItem value="reject" label="Reject" />
                          </SegmentedControl>
                        }
                      />
                    ))}
                  </List>

                  {imsSummary && (
                    <VStack gap={2}>
                      <HStack gap={2} vAlign="center">
                        <StatusDot variant="success" label="Updated" />
                        <Text weight="medium">
                          Safe tax credit: {formatInr(imsSummary.recomputed_2b_net_itc)} · Held:{' '}
                          {formatInr(imsSummary.held_pending_itc)}
                        </Text>
                      </HStack>
                      <CADetailsDisclosure details={imsSummary.plain_english_summary || ''} />
                    </VStack>
                  )}

                  <HStack gap={2} wrap="wrap">
                    <Button
                      label="Upload more bills"
                      variant="secondary"
                      onClick={() => fileRef.current?.click()}
                    />
                    <Button
                      label="Continue to return & CA export"
                      variant="primary"
                      isLoading={isLoading}
                      isDisabled={!periodIsValid}
                      onClick={() => void goToStep3()}
                    />
                  </HStack>
                </VStack>
              )}
            </VStack>
          )}
        </Step>

        <Step step={2} label="3. Prepare GST files for gst.gov.in or your CA" isDisabled={2 > activeStep}>
          {activeStep === 2 && (
            <VStack gap={4} paddingBlockEnd={2}>
              {!isSampleMode && !activeGstin && (
                <Banner
                  status="warning"
                  collapsible={false}
                  title="Add your 15-digit GSTIN to prepare a return"
                  description="Enter your GSTIN in Setup → Business Details so Lemon can prepare your real GST files."
                  endContent={
                    <Button
                      label="Go to Setup"
                      variant="secondary"
                      size="sm"
                      onClick={() => onJumpToNav('setup')}
                    />
                  }
                />
              )}

              {compiledFiling &&
                (isBlocked ? (
                  <Banner
                    status="error"
                    collapsible={false}
                    title="Fix blocking issue before downloading GST files"
                    description={
                      compiledFiling.plain_english_summary ||
                      compiledFiling.result?.plain_english_summary ||
                      compiledFiling.error ||
                      'Lemon found a blocking integrity issue in these GST figures.'
                    }
                  />
                ) : isCleanVerified ? (
                  <Banner
                    status="success"
                    collapsible={false}
                    title="GSTR-1 & GSTR-3B compiled and validated"
                    description={
                      compiledFiling.plain_english_summary ||
                      `Official GSTN offline JSON files for ${
                        periodLabel || activeReturnPeriod
                      } are ready to download.`
                    }
                  />
                ) : (
                  <Banner
                    status="warning"
                    collapsible={false}
                    title="Draft compiled — review items before filing"
                    description={
                      compiledFiling.plain_english_summary ||
                      compiledFiling.result?.plain_english_summary ||
                      'Some items need your review before filing.'
                    }
                  />
                ))}

              {compiledFiling && (
                <VStack gap={1}>
                  <Text weight="medium" hasTabularNumbers>
                    {`${ordersIncludedCount} of ${ordersTotalCount} orders included in this return`}
                  </Text>
                  {ordersExcludedReasons.length > 0 && (
                    <Collapsible
                      defaultIsOpen={false}
                      trigger={
                        <Text type="supporting" color="secondary" weight="medium">
                          {`Why were ${ordersExcludedReasons.length} order issue(s) left out?`}
                        </Text>
                      }>
                      <VStack gap={1} paddingBlockStart={1}>
                        {ordersExcludedReasons.map((reason, idx) => (
                          <Text
                            key={`order-exclusion-${idx}`}
                            type="supporting"
                            color="secondary">
                            {reason}
                          </Text>
                        ))}
                      </VStack>
                    </Collapsible>
                  )}
                </VStack>
              )}

              {excludedBillNotes.length > 0 && (
                <Banner
                  status="warning"
                  collapsible={false}
                  title={`${excludedBillNotes.length} bill(s) left out of this return`}
                  description={excludedBillNotes.join(' ')}
                />
              )}

              {compiledFiling && compiledFiling.result && (
                <VStack gap={2}>
                  <Heading level={4}>Compiled GST filing summary</Heading>
                  <MetadataList columns="multi" orientation="vertical">
                    <MetadataListItem label="Estimated cash tax to pay">
                      {formatInr(utilization?.total_cash_payable)}
                    </MetadataListItem>
                    <MetadataListItem label="Sales compiled">
                      {salesCompiledLabel}
                    </MetadataListItem>
                    <MetadataListItem label="Output GST on sales">
                      {formatInr(
                        addMoneyStrings([
                          utilization?.output_igst,
                          utilization?.output_cgst,
                          utilization?.output_sgst,
                        ]),
                      )}
                    </MetadataListItem>
                    <MetadataListItem label="Reverse-charge / foreign software tax">
                      {`${formatInr(
                        addMoneyStrings([
                          compiledFiling.rcm_igst,
                          compiledFiling.rcm_cgst,
                          compiledFiling.rcm_sgst,
                        ]),
                      )} on taxable value ${formatInr(compiledFiling.rcm_taxable_value)}`}
                    </MetadataListItem>
                    <MetadataListItem label="Opening credit applied">
                      {formatInr(
                        addMoneyStrings([
                          openingApplied.igst,
                          openingApplied.cgst,
                          openingApplied.sgst,
                        ]),
                      )}
                    </MetadataListItem>
                    <MetadataListItem label="Safe purchase credit">
                      {`${formatInr(
                        utilization?.table_4a5_eligible_itc,
                      )} (plus ${formatInr(utilization?.table_4a3_rcm_itc)} reverse-charge credit)`}
                    </MetadataListItem>
                    <MetadataListItem label="Credit carried forward">
                      {formatInr(
                        addMoneyStrings([
                          utilization?.closing_itc_igst,
                          utilization?.closing_itc_cgst,
                          utilization?.closing_itc_sgst,
                        ]),
                      )}
                    </MetadataListItem>
                  </MetadataList>
                  <Text type="supporting" color="secondary">
                    Signing method for your business:{' '}
                    {isCorp
                      ? 'Director USB Key (mandatory for companies & LLPs)'
                      : 'Phone OTP (allowed for solo founders & partnerships)'}
                  </Text>
                  <CADetailsDisclosure details={buildCaDetails(compiledFiling)} />
                </VStack>
              )}

              <Section variant="muted" padding={4}>
                <VStack gap={3}>
                  <VStack gap={1}>
                    <Heading level={4}>Opening GST credit carried forward (optional)</Heading>
                    <Text color="secondary" type="supporting">
                      Enter any leftover IGST, CGST, or SGST balance from your gst.gov.in
                      Electronic Credit Ledger. Lemon saves it for this month and applies it before
                      cash tax.
                    </Text>
                  </VStack>
                  <Grid columns={{minWidth: 160}} gap={3}>
                    <TextInput
                      label="Opening IGST (₹)"
                      inputMode="decimal"
                      value={openingIgst}
                      status={moneyFieldStatus(openingIgst)}
                      onChange={(value) => {
                        setOpeningIgst(value);
                        setOpeningLedgerDirty(true);
                      }}
                    />
                    <TextInput
                      label="Opening CGST (₹)"
                      inputMode="decimal"
                      value={openingCgst}
                      status={moneyFieldStatus(openingCgst)}
                      onChange={(value) => {
                        setOpeningCgst(value);
                        setOpeningLedgerDirty(true);
                      }}
                    />
                    <TextInput
                      label="Opening SGST (₹)"
                      inputMode="decimal"
                      value={openingSgst}
                      status={moneyFieldStatus(openingSgst)}
                      onChange={(value) => {
                        setOpeningSgst(value);
                        setOpeningLedgerDirty(true);
                      }}
                    />
                  </Grid>
                  <HStack gap={2} wrap="wrap" vAlign="center">
                    <Button
                      label="Save & recalculate"
                      variant="secondary"
                      size="sm"
                      isLoading={isOpeningSaving}
                      isDisabled={!periodIsValid || isLoading}
                      onClick={() => void saveAndRecalculateOpeningLedger()}
                    />
                    {openingLedgerDirty && (
                      <Text type="supporting" color="secondary">
                        Unsaved changes — save to update cash tax and GSTR-3B.
                      </Text>
                    )}
                  </HStack>
                </VStack>
              </Section>

              {!isSampleMode &&
                (compiledFiling
                  ? !compiledFiling.has_sales_data
                  : workspace.latest_sales_recon === null) && (
                  <CheckboxInput
                    label="This is a Nil return — no sales were uploaded for this month"
                    value={nilReturnConfirmed}
                    onChange={setNilReturnConfirmed}
                  />
                )}

              <CheckboxInput
                label={
                  isSampleMode
                    ? 'I confirm these sample figures and want Lemon to prepare sample GST files'
                    : 'I confirm these monthly figures are correct and want Lemon to prepare my official GST files'
                }
                value={confirmStage}
                onChange={setConfirmStage}
              />

              <HStack gap={2} wrap="wrap">
                <Button
                  label={isSampleMode ? 'Confirm & prepare sample files' : 'Confirm & prepare GST files'}
                  variant="primary"
                  isLoading={isLoading}
                  isDisabled={!periodIsValid}
                  onClick={() => void confirmAndPrepareFiling()}
                />
              </HStack>

              {stagedBanner && (
                <Banner
                  status={stagedBanner.status}
                  collapsible={false}
                  title={stagedBanner.title}
                  description={stagedBanner.description}
                />
              )}

              <Divider />

              <VStack gap={2}>
                <Text weight="medium">Download official GST & CA files</Text>
                <HStack gap={2} wrap="wrap">
                  <Button
                    label="Download Complete CA Audit Pack (.zip)"
                    variant="primary"
                    size="sm"
                    isLoading={isLoading}
                    isDisabled={!periodIsValid || (!isSampleMode && !activeGstin)}
                    onClick={() => void downloadCompleteAuditPack()}
                  />
                  <Button
                    label="GSTR-1 Offline JSON"
                    variant="primary"
                    size="sm"
                    isDisabled={
                      !activeGstin ||
                      isBlocked ||
                      !schemaGstr1Valid ||
                      !compiledFiling?.gstr1_offline_json_text
                    }
                    onClick={() => downloadOfficialJson('gstr1')}
                  />
                  <Button
                    label="GSTR-3B Offline JSON"
                    variant="primary"
                    size="sm"
                    isDisabled={
                      !activeGstin ||
                      isBlocked ||
                      !schemaGstr3bValid ||
                      !compiledFiling?.gstr3b_offline_json_text
                    }
                    onClick={() => downloadOfficialJson('gstr3b')}
                  />
                  <Button
                    label="Tally Prime XML"
                    variant="secondary"
                    size="sm"
                    onClick={() => void downloadCAPack('tally_xml')}
                  />
                  <Button
                    label="Zoho Books CSV"
                    variant="secondary"
                    size="sm"
                    onClick={() => void downloadCAPack('zoho_csv')}
                  />
                  <Button
                    label="Portal Match CSV"
                    variant="secondary"
                    size="sm"
                    onClick={() => void downloadCAPack('gstr2b_csv')}
                  />
                </HStack>
                <Text type="supporting" color="secondary">
                  One SHA-256-verified ZIP: GSTR-1 & GSTR-3B offline JSONs, GSTR-2B recon,
                  registers, TDS 26Q, Tally XML, balanced Trial Balance, original bills,
                  MANIFEST.txt and the ROC Deadline Tracker & CA Audit Data Room summary.
                </Text>
              </VStack>
            </VStack>
          )}
        </Step>
      </Stepper>
    </VStack>
  );
}
