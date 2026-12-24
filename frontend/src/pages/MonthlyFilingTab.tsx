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
import {SegmentedControl, SegmentedControlItem} from '@astryxdesign/core/SegmentedControl';
import {HStack, StackItem, VStack} from '@astryxdesign/core/Stack';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {DocumentTextIcon} from '@heroicons/react/24/outline';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {
  confirmGstr2bNearMatch,
  downloadCompleteCAAuditPack,
  getCreditChoices,
  getLiveSyncStatus,
  getOpeningCreditLedger,
  prepareMonthlyFiling,
  saveCreditChoice,
  saveOpeningCreditLedger,
  syncLiveMonth,
  triggerTextDownload,
} from '../lib/api';
import {downloadCaFile, TALLY_IMPORT_HINT, type CaFileFormat} from '../lib/caFiles';
import {
  addMoneyStrings,
  formatDay,
  formatInr,
  formatMonth,
  getTodayIsoDate,
  isCorporateEntity,
  plainText,
} from '../lib/constants';
import type {
  BrandProfile,
  CreditChoice,
  CreditChoiceBill,
  CreditChoicesResponse,
  LiveSyncStatusResponse,
  MonthOverview,
  NavDestination,
  UnifiedFilingPreparePayload,
  UnifiedFilingPrepareResponse,
  WorkspaceStateResponse,
} from '../lib/types';

interface MonthlyFilingTabProps {
  profile: BrandProfile;
  workspace: WorkspaceStateResponse;
  /** The selected month, or null while it loads. */
  month: MonthOverview | null;
  activeReturnPeriod: string;
  requestedStep?: number | null;
  onClearRequestedStep?: () => void;
  onJumpToNav: (dest: NavDestination) => void;
  onDropFiles: (files: File[]) => void;
  onMutated: () => Promise<void>;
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

function TextLines({title, lines}: {title: string; lines: string[]}) {
  if (lines.length === 0) {
    return null;
  }
  const texts = (
    <VStack gap={1}>
      {lines.map((line, idx) => (
        <Text key={`${title}-${idx}`} type="supporting" color="secondary">
          {plainText(line)}
        </Text>
      ))}
    </VStack>
  );
  if (lines.length > 5) {
    return (
      <Collapsible
        defaultIsOpen={false}
        trigger={<Text weight="medium">{`${title} (${lines.length})`}</Text>}>
        {texts}
      </Collapsible>
    );
  }
  return (
    <VStack gap={1}>
      <Text weight="medium">{title}</Text>
      {texts}
    </VStack>
  );
}

function creditChoiceValue(bill: CreditChoiceBill): string {
  const choice = bill.choice || '';
  return choice === '' && !bill.is_late ? 'claim' : choice;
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
  month,
  activeReturnPeriod,
  requestedStep,
  onClearRequestedStep,
  onJumpToNav,
  onDropFiles,
  onMutated,
}: MonthlyFilingTabProps) {
  const showToast = useToast();
  const fileRef = useRef<HTMLInputElement | null>(null);
  const periodRef = useRef(activeReturnPeriod);
  periodRef.current = activeReturnPeriod;
  const pendingAutoPrepareRef = useRef(false);
  const [activeStep, setActiveStep] = useState(0);
  const [step1Summary, setStep1Summary] = useState('');
  const [step2Summary, setStep2Summary] = useState('');
  const [credit, setCredit] = useState<CreditChoicesResponse | null>(null);
  const [creditError, setCreditError] = useState('');
  const [savingBillId, setSavingBillId] = useState('');
  const [busyNearMatchKey, setBusyNearMatchKey] = useState('');
  const [compiledFiling, setCompiledFiling] = useState<UnifiedFilingPrepareResponse | null>(
    null,
  );
  const [filingError, setFilingError] = useState('');
  const [confirmStage, setConfirmStage] = useState(false);
  const [isConfirmed, setIsConfirmed] = useState(false);
  const [nilReturnConfirmed, setNilReturnConfirmed] = useState(false);
  const [isLoading, setIsLoading] = useState(false);
  const [isOpeningSaving, setIsOpeningSaving] = useState(false);
  const [openingIgst, setOpeningIgst] = useState('0.00');
  const [openingCgst, setOpeningCgst] = useState('0.00');
  const [openingSgst, setOpeningSgst] = useState('0.00');
  const [openingLedgerDirty, setOpeningLedgerDirty] = useState(false);
  const [liveSyncStatus, setLiveSyncStatus] = useState<LiveSyncStatusResponse | null>(null);
  const [isLiveSyncing, setIsLiveSyncing] = useState(false);

  useEffect(() => {
    let cancelled = false;
    void getLiveSyncStatus().then((res) => {
      if (!cancelled && res.ok) {
        setLiveSyncStatus(res.data);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [profile.brand_id]);

  async function handleLiveSyncShortcut() {
    setIsLiveSyncing(true);
    const res = await syncLiveMonth({
      return_period: activeReturnPeriod,
      seller_state: profile.brand_state,
    });
    setIsLiveSyncing(false);
    showToast({
      body: res.data.plain_english_summary || res.error || 'Checked live store & payout accounts.',
      type: res.safeEndState === 'hard_integrity_block' ? 'error' : 'info',
      uniqueID: 'filing-live-sync',
    });
    await onMutated();
  }

  const isSampleMode = workspace.seeded;
  const isCorp = isCorporateEntity(profile.entity_type);
  const authMode: 'dsc_class3' | 'evc_otp' = isCorp ? 'dsc_class3' : 'evc_otp';
  const activeGstin = profile.brand_gstin.trim();
  const monthLabel = formatMonth(activeReturnPeriod);
  const waitingCount = month?.inbox.snapshot.pending_count ?? 0;
  const hasSales = Boolean(
    month && (month.workspace.latest_sales_recon || month.marketplaces.length > 0),
  );

  // Every month starts at step 1: its bills and sales are different.
  useEffect(() => {
    setStep1Summary('');
    setStep2Summary('');
    setConfirmStage(false);
    setIsConfirmed(false);
    setActiveStep(
      requestedStep !== null && requestedStep !== undefined && requestedStep >= 0 && requestedStep <= 2
        ? requestedStep
        : 0,
    );
    setNilReturnConfirmed(false);
    setCredit(null);
    setCreditError('');
  }, [activeReturnPeriod, profile.brand_id, workspace.seeded]);

  useEffect(() => {
    if (
      requestedStep !== null &&
      requestedStep !== undefined &&
      requestedStep >= 0 &&
      requestedStep <= 2
    ) {
      if (requestedStep === 2) {
        pendingAutoPrepareRef.current = true;
      }
      setActiveStep(requestedStep);
      onClearRequestedStep?.();
    }
  }, [requestedStep, onClearRequestedStep]);

  useEffect(() => {
    if (!pendingAutoPrepareRef.current || activeStep !== 2) {
      return;
    }
    if (!activeGstin) {
      pendingAutoPrepareRef.current = false;
      return;
    }
    if (isLoading || compiledFiling) {
      return;
    }
    pendingAutoPrepareRef.current = false;
    void runPrepare({
      sendOpening: false,
      persistOpening: false,
      normalizedOpening: null,
    });
  }, [activeStep, activeGstin, activeReturnPeriod, isLoading, compiledFiling]);

  useEffect(() => {
    setCompiledFiling(null);
    setFilingError('');
    let cancelled = false;
    void (async () => {
      const res = await getCreditChoices(activeReturnPeriod);
      if (cancelled) {
        return;
      }
      if (res.ok) {
        setCredit(res.data);
        setCreditError('');
      } else {
        setCredit(null);
        setCreditError(res.data.error || res.error || 'Could not load your supplier bills.');
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [
    activeReturnPeriod,
    profile.brand_id,
    workspace.seeded,
    workspace.verified_bills,
    workspace.pending_bills,
    workspace.latest_sales_recon,
    workspace.latest_gstr2b_recon,
  ]);

  useEffect(() => {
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

  // New figures need a new yes.
  useEffect(() => {
    if (!compiledFiling) {
      setIsConfirmed(false);
    }
  }, [compiledFiling]);

  const creditBills = credit?.bills ?? [];
  const hasOpeningCredit = [openingIgst, openingCgst, openingSgst].some(
    (amount) => Number(amount) > 0,
  );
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
  const isCleanVerified = Boolean(
    compiledFiling && !isBlocked && compiledFiling.safe_end_state === 'auto_verified',
  );
  const ordersTotalCount = compiledFiling?.orders_total_count ?? 0;
  const ordersIncludedCount = compiledFiling?.orders_included_count ?? 0;
  const ordersExcludedReasons = compiledFiling?.orders_excluded_reasons ?? [];
  const excludedBillNotes = compiledFiling?.excluded_bill_notes ?? [];
  const openPoints = compiledFiling?.open_points ?? [];
  const portalSteps = compiledFiling?.portal_steps ?? [];
  const moneyNotes = compiledFiling?.money_notes ?? [];
  const shownElsewhere = new Set([
    ...ordersExcludedReasons,
    ...excludedBillNotes,
    ...portalSteps,
    ...moneyNotes,
  ]);
  const otherNotes = (compiledFiling?.warnings ?? []).filter((note) => !shownElsewhere.has(note));
  const utilization = compiledFiling?.result?.gstr3b_utilization;
  const openingApplied = compiledFiling?.opening_credit_ledger;
  const orderReasonLines = (
    <VStack gap={1} paddingBlockStart={1}>
      {ordersExcludedReasons.map((reason, idx) => (
        <Text key={`order-exclusion-${idx}`} type="supporting" color="secondary">
          {plainText(reason)}
        </Text>
      ))}
    </VStack>
  );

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
      as_of_date: getTodayIsoDate(),
      auth_mode: authMode,
    };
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
  }): Promise<UnifiedFilingPrepareResponse | null> {
    const period = activeReturnPeriod;
    setIsLoading(true);
    setFilingError('');
    const res = await prepareMonthlyFiling(period, makePreparePayload(opts));
    setIsLoading(false);
    if (periodRef.current !== period) {
      return null;
    }
    const raw = res.data;
    const hasResult = Boolean(
      raw?.schema_validation || raw?.result || raw?.gstr1_valid !== undefined,
    );
    if (!raw || (!res.ok && !hasResult)) {
      setCompiledFiling(null);
      setFilingError(plainText(res.error) || 'Could not prepare your GST filing.');
      return null;
    }
    const normalized: UnifiedFilingPrepareResponse = {
      ...raw,
      safe_end_state: raw.safe_end_state || res.safeEndState,
      gstr1_valid: raw.gstr1_valid ?? raw.schema_validation?.gstr1_valid,
      gstr3b_valid: raw.gstr3b_valid ?? raw.schema_validation?.gstr3b_valid,
    };
    setCompiledFiling(normalized);
    if (normalized.opening_credit_ledger) {
      setOpeningIgst(normalized.opening_credit_ledger.igst || '0.00');
      setOpeningCgst(normalized.opening_credit_ledger.cgst || '0.00');
      setOpeningSgst(normalized.opening_credit_ledger.sgst || '0.00');
      setOpeningLedgerDirty(false);
    }
    return normalized;
  }

  async function changeCreditChoice(bill: CreditChoiceBill, choice: CreditChoice) {
    const previous = bill.choice || '';
    const period = activeReturnPeriod;
    const setChoice = (value: CreditChoice) =>
      setCredit((current) =>
        current
          ? {
              ...current,
              bills: (current.bills ?? []).map((item) =>
                item.bill_id === bill.bill_id ? {...item, choice: value} : item,
              ),
            }
          : current,
      );
    setSavingBillId(bill.bill_id);
    setCreditError('');
    setChoice(choice);
    const res = await saveCreditChoice({bill_id: bill.bill_id, return_period: period, choice});
    setSavingBillId('');
    if (!res.ok) {
      setChoice(previous);
      setCreditError(plainText(res.data.error || res.error) || 'Could not save that choice.');
      return;
    }
    setCompiledFiling(null);
    setFilingError('');
    await onMutated();
  }

  function goToStep2() {
    if (!month) {
      return;
    }
    const {total_bills: total, auto_verified_bills_count: ready} = month.workspace;
    setStep1Summary(
      `${hasSales ? 'Sales added' : 'No sales added'} · ${
        total === 0 ? 'no bills' : `${ready} of ${total} bills ready`
      }`,
    );
    setActiveStep(1);
  }

  async function goToStep3() {
    const leftOut = creditBills.filter(
      (bill) => bill.choice === 'hold' || bill.choice === 'reject',
    ).length;
    setStep2Summary(
      creditBills.length === 0
        ? 'No supplier bills'
        : `${creditBills.length} supplier ${creditBills.length === 1 ? 'bill' : 'bills'}${
            leftOut > 0 ? ` · ${leftOut} held or rejected` : ''
          }`,
    );
    setActiveStep(2);
    if (!activeGstin) {
      setCompiledFiling(null);
      return;
    }
    let normalizedOpening: {igst: string; cgst: string; sgst: string} | null = null;
    if (openingLedgerDirty) {
      normalizedOpening = validateOpeningLedgerInputs();
      if (!normalizedOpening) {
        setFilingError('Check the opening GST credit amounts — use numbers up to 2 decimals.');
        return;
      }
    }
    await runPrepare({
      sendOpening: openingLedgerDirty,
      persistOpening: openingLedgerDirty,
      normalizedOpening,
    });
  }

  async function saveAndRecalculateOpeningLedger() {
    const normalized = validateOpeningLedgerInputs();
    if (!normalized) {
      setFilingError('Enter valid opening credit amounts (0 or more, up to 2 decimals).');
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
      setFilingError(saveRes.error || 'Could not save the opening GST credit.');
      return;
    }
    setOpeningIgst(normalized.igst);
    setOpeningCgst(normalized.cgst);
    setOpeningSgst(normalized.sgst);
    setOpeningLedgerDirty(false);
    setFilingError('');
    if (!activeGstin) {
      setIsOpeningSaving(false);
      showToast({
        body: 'Opening GST credit saved. Add your 15-digit GSTIN in Setup to prepare the return.',
        type: 'info',
        uniqueID: 'opening-ledger-saved',
      });
      return;
    }
    const prepared = await runPrepare({
      sendOpening: false,
      persistOpening: false,
      normalizedOpening: null,
    });
    setIsOpeningSaving(false);
    setIsConfirmed(false);
    if (prepared) {
      showToast({
        body: 'Opening GST credit saved. Your figures were calculated again.',
        type: 'info',
        uniqueID: 'opening-ledger-saved',
      });
    }
  }

  async function confirmAndPrepareFiling() {
    if (!activeGstin) {
      setFilingError(
        'Add your 15-digit GSTIN in Setup, Your Business, before preparing a GST return.',
      );
      return;
    }
    if (!confirmStage) {
      setFilingError('Tick the confirmation box before preparing your GST return.');
      return;
    }
    let normalizedOpening: {igst: string; cgst: string; sgst: string} | null = null;
    if (openingLedgerDirty) {
      normalizedOpening = validateOpeningLedgerInputs();
      if (!normalizedOpening) {
        setFilingError('Check the opening GST credit amounts — use numbers up to 2 decimals.');
        return;
      }
    }
    const prepared = await runPrepare({
      sendOpening: openingLedgerDirty,
      persistOpening: openingLedgerDirty,
      normalizedOpening,
    });
    setIsConfirmed(prepared !== null);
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
    if (!activeGstin) {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup, Your Business, first.',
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
      body: `Downloaded ${res.filename} (${res.filesCount} files).`,
      type: 'info',
      uniqueID: 'filing-audit-pack-ok',
    });
  }

  async function downloadCAPack(format: CaFileFormat) {
    showToast({...(await downloadCaFile(format, activeReturnPeriod)), uniqueID: 'filing-ca-file'});
  }

  return (
    <VStack gap={5} maxWidth={800}>
      <input
        ref={fileRef}
        type="file"
        multiple
        accept=".pdf,.png,.jpg,.jpeg,.webp,.txt,.csv,.tsv,.xlsx,.xls,.json"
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
        <Heading level={2}>GST return for {monthLabel}</Heading>
        <Text color="secondary">
          Check the month, check the credit from your suppliers, then get the files for gst.gov.in
          or your CA.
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
              {!month ? (
                <RouteLoader label={`Loading ${monthLabel}…`} />
              ) : waitingCount > 0 ? (
                <Banner
                  status="warning"
                  collapsible={false}
                  title={`${waitingCount} ${
                    waitingCount === 1 ? 'item' : 'items'
                  } for ${monthLabel} still waiting in To-Do`}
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
              ) : !hasSales ? (
                <Banner
                  status="info"
                  collapsible={false}
                  title={`No sales added for ${monthLabel} yet`}
                  description="Upload your sales files first, or continue if you sold nothing this month."
                />
              ) : (
                <Banner
                  status="success"
                  collapsible={false}
                  title={`Nothing for ${monthLabel} is waiting in To-Do`}
                  description={`GST credit you can claim: ${formatInr(
                    month.inbox.snapshot.bills_credit_safe_inr,
                  )}.`}
                />
              )}

              <Text weight="medium">Month: {monthLabel}</Text>

              <HStack gap={2} wrap="wrap">
                {liveSyncStatus?.any_connected && !liveSyncStatus.offline_mode && (
                  <Button
                    label={`Sync ${monthLabel} live (1 click)`}
                    variant="secondary"
                    isLoading={isLiveSyncing}
                    onClick={() => void handleLiveSyncShortcut()}
                  />
                )}
                {month && !hasSales && (
                  <Button
                    label="Upload sales or bills"
                    variant="secondary"
                    onClick={() => fileRef.current?.click()}
                  />
                )}
                <Button
                  label="Continue to supplier bills"
                  variant="primary"
                  isDisabled={!month}
                  onClick={goToStep2}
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
              {credit?.has_gst_file === false && (
                <Banner
                  status="info"
                  collapsible={false}
                  title={`Add your GST credit file (GSTR-2B) for ${monthLabel}. Without it Lemon claims no credit from Indian suppliers.`}
                  endContent={
                    <Button
                      label="Upload GST credit file"
                      variant="secondary"
                      size="sm"
                      onClick={() => fileRef.current?.click()}
                    />
                  }
                />
              )}
              {creditError && (
                <Banner status="error" collapsible={false} title={creditError} />
              )}
              {(month?.workspace.latest_gstr2b_recon?.near_match_suggestions?.length ?? 0) > 0 && (
                <VStack gap={2}>
                  <Text weight="semibold">Are these the same invoice?</Text>
                  <Text type="supporting" color="secondary">
                    Confirming updates your saved bill&apos;s invoice number to match GSTR-2B and
                    unlocks that GST credit immediately.
                  </Text>
                  <List density="compact" hasDividers>
                    {(month?.workspace.latest_gstr2b_recon?.near_match_suggestions ?? []).map(
                      (sug) => {
                        const rowKey = `${sug.supplier_gstin}:${sug.books_invoice_no}:${sug.gstr2b_invoice_no}`;
                        return (
                          <ListItem
                            key={rowKey}
                            label={`${sug.supplier_name || sug.supplier_gstin}: Your bill "${sug.books_invoice_no}" vs Portal "${sug.gstr2b_invoice_no}"`}
                            description={`${sug.reason} · Unlocks ${formatInr(sug.gstr2b_tax)} GST credit.`}
                            endContent={
                              <HStack gap={1.5}>
                                <Button
                                  label="Yes, same invoice"
                                  variant="primary"
                                  size="sm"
                                  isLoading={busyNearMatchKey === rowKey}
                                  isDisabled={busyNearMatchKey !== ''}
                                  onClick={() => {
                                    void (async () => {
                                      setBusyNearMatchKey(rowKey);
                                      const res = await confirmGstr2bNearMatch({
                                        supplier_gstin: sug.supplier_gstin,
                                        books_invoice_no: sug.books_invoice_no,
                                        gstr2b_invoice_no: sug.gstr2b_invoice_no,
                                        decision: 'confirm',
                                        return_period: activeReturnPeriod,
                                        company_id: profile.brand_id || undefined,
                                      });
                                      setBusyNearMatchKey('');
                                      showToast({
                                        body: res.ok
                                          ? res.data.founder_approved === false
                                            ? `Linked ${sug.gstr2b_invoice_no}. Approve the bill in To-Do to unlock its credit.`
                                            : `Linked ${sug.gstr2b_invoice_no} and updated GST credit.`
                                          : res.data.error || res.error || 'Could not confirm invoice match.',
                                        type: res.ok ? 'info' : 'error',
                                        uniqueID: `filing-nm-${rowKey}`,
                                      });
                                      if (res.ok) {
                                        await onMutated();
                                      }
                                    })();
                                  }}
                                />
                                <Button
                                  label="No, keep separate"
                                  variant="ghost"
                                  size="sm"
                                  isDisabled={busyNearMatchKey !== ''}
                                  onClick={() => {
                                    void (async () => {
                                      setBusyNearMatchKey(rowKey);
                                      const res = await confirmGstr2bNearMatch({
                                        supplier_gstin: sug.supplier_gstin,
                                        books_invoice_no: sug.books_invoice_no,
                                        gstr2b_invoice_no: sug.gstr2b_invoice_no,
                                        decision: 'dismiss',
                                        return_period: activeReturnPeriod,
                                        company_id: profile.brand_id || undefined,
                                      });
                                      setBusyNearMatchKey('');
                                      showToast({
                                        body: res.ok
                                          ? 'Kept invoices separate — suggestion dismissed.'
                                          : res.data.error || res.error || 'Could not dismiss invoice match.',
                                        type: res.ok ? 'info' : 'error',
                                        uniqueID: `filing-nm-dis-${rowKey}`,
                                      });
                                      if (res.ok) {
                                        await onMutated();
                                      }
                                    })();
                                  }}
                                />
                              </HStack>
                            }
                          />
                        );
                      },
                    )}
                  </List>
                </VStack>
              )}
              {creditBills.length === 0 ? (
                <EmptyState
                  title={credit ? 'No supplier bills to review yet' : 'Supplier bills not loaded'}
                  description="Upload your supplier bills or your GST credit file (GSTR-2B), or continue without them."
                  icon={<Icon icon={DocumentTextIcon} size="lg" />}
                  isCompact
                />
              ) : (
                <VStack gap={2}>
                  <Text type="supporting" color="secondary">
                    Hold keeps a bill for a later month. Reject means the bill is not yours or is
                    wrong.
                  </Text>
                  <List density="balanced" hasDividers edge="flush">
                    {creditBills.map((bill) => (
                      <ListItem
                        key={bill.bill_id}
                        label={bill.vendor_name || 'Supplier'}
                        description={
                          <VStack gap={2} hAlign="start">
                            <Text type="supporting" color="secondary">
                              Invoice {bill.invoice_no || 'without number'}
                              {bill.invoice_date ? `, ${formatDay(bill.invoice_date)}` : ''}, GST{' '}
                              {formatInr(bill.gst)}
                            </Text>
                            {bill.needs_fix ? (
                              <Text type="supporting" color="secondary">
                                Not in this return yet. Finish this bill in To-Do first.
                              </Text>
                            ) : bill.blocked ? (
                              <Text type="supporting" color="secondary">
                                No credit allowed (food, personal use)
                              </Text>
                            ) : (
                              <>
                                {bill.is_late && (
                                  <Text type="supporting" color="secondary">
                                    The supplier reported this older bill only now.
                                  </Text>
                                )}
                                {!bill.in_gst_file && (
                                  <Text type="supporting" color="secondary">
                                    Not in your GST credit file yet, so no credit this month.
                                  </Text>
                                )}
                                <SegmentedControl
                                  label={`Credit for invoice ${bill.invoice_no || bill.bill_id}`}
                                  size="sm"
                                  value={creditChoiceValue(bill)}
                                  isDisabled={savingBillId !== ''}
                                  onChange={(value) =>
                                    void changeCreditChoice(bill, value as CreditChoice)
                                  }>
                                  <SegmentedControlItem
                                    value="claim"
                                    label={bill.is_late ? 'Not claimed before' : 'Claim'}
                                  />
                                  {bill.is_late ? (
                                    <SegmentedControlItem
                                      value="already_claimed"
                                      label="Already claimed"
                                    />
                                  ) : null}
                                  <SegmentedControlItem value="hold" label="Hold" />
                                  {!bill.is_late ? (
                                    <SegmentedControlItem value="reject" label="Reject" />
                                  ) : null}
                                </SegmentedControl>
                              </>
                            )}
                          </VStack>
                        }
                      />
                    ))}
                  </List>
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
                  isLoading={isLoading || savingBillId !== ''}
                  onClick={() => void goToStep3()}
                />
              </HStack>
            </VStack>
          )}
        </Step>

        <Step step={2} label="3. Prepare GST files for gst.gov.in or your CA" isDisabled={2 > activeStep}>
          {activeStep === 2 && (
            <VStack gap={4} paddingBlockEnd={2}>
              {!activeGstin && (
                <Banner
                  status="warning"
                  collapsible={false}
                  title="Add your 15-digit GSTIN to prepare a return"
                  description="Enter your GSTIN in Setup, Your Business, so Lemon can prepare your real GST files."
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

              {filingError ? (
                <Banner status="error" collapsible={false} title={filingError} />
              ) : compiledFiling ? (
                <Banner
                  status={isBlocked ? 'error' : isCleanVerified ? 'success' : 'warning'}
                  collapsible={false}
                  title={
                    isBlocked
                      ? 'Fix this before filing'
                      : isCleanVerified
                        ? 'Your GST files are ready to download'
                        : 'Draft: check the items below before filing'
                  }
                  description={plainText(
                    compiledFiling.plain_english_summary ||
                      compiledFiling.result?.plain_english_summary ||
                      compiledFiling.error,
                  )}
                />
              ) : null}

              {portalSteps.length > 0 && (
                <Banner
                  status="info"
                  collapsible={false}
                  title="One more step on the GST portal"
                  description={
                    <VStack gap={1}>
                      {portalSteps.map((line, idx) => (
                        <Text key={`portal-${idx}`} type="supporting">
                          {plainText(line)}
                        </Text>
                      ))}
                    </VStack>
                  }
                />
              )}

              {ordersTotalCount > 0 && (
                <VStack gap={1}>
                  <Text weight="medium" hasTabularNumbers>
                    {`${ordersIncludedCount} of ${ordersTotalCount} orders are in this return`}
                  </Text>
                  {ordersExcludedReasons.length > 5 ? (
                    <Collapsible
                      defaultIsOpen={false}
                      trigger={
                        <Text type="supporting" color="secondary" weight="medium">
                          {`Why were orders left out? (${ordersExcludedReasons.length})`}
                        </Text>
                      }>
                      {orderReasonLines}
                    </Collapsible>
                  ) : (
                    orderReasonLines
                  )}
                </VStack>
              )}

              <TextLines
                title={
                  excludedBillNotes.length === 1
                    ? '1 bill is not in this return'
                    : `${excludedBillNotes.length} bills are not in this return`
                }
                lines={excludedBillNotes}
              />

              <TextLines title="Please check" lines={openPoints} />

              {ordersExcludedReasons.length + excludedBillNotes.length + openPoints.length > 0 && (
                <HStack>
                  <Button
                    label="Open To-Do"
                    variant="secondary"
                    size="sm"
                    onClick={() => onJumpToNav('todo')}
                  />
                </HStack>
              )}

              {compiledFiling?.result && (
                <VStack gap={2}>
                  <VStack gap={0.5}>
                    <Text type="supporting" color="secondary">
                      GST to pay in cash
                    </Text>
                    <Heading level={3} type="display-3">
                      {formatInr(utilization?.total_cash_payable)}
                    </Heading>
                  </VStack>
                  <MetadataList columns="multi" orientation="vertical">
                    <MetadataListItem label="GST on your sales">
                      {formatInr(
                        addMoneyStrings([
                          utilization?.output_igst,
                          utilization?.output_cgst,
                          utilization?.output_sgst,
                        ]),
                      )}
                    </MetadataListItem>
                    <MetadataListItem label="GST you pay yourself and claim back (reverse charge)">
                      {formatInr(
                        addMoneyStrings([
                          compiledFiling.rcm_igst,
                          compiledFiling.rcm_cgst,
                          compiledFiling.rcm_sgst,
                        ]),
                      )}
                    </MetadataListItem>
                    <MetadataListItem label="Credit from suppliers">
                      {formatInr(utilization?.table_4a5_eligible_itc)}
                    </MetadataListItem>
                    <MetadataListItem label="Reverse charge credit">
                      {formatInr(
                        addMoneyStrings([
                          utilization?.table_4a2_import_services_itc,
                          utilization?.table_4a3_rcm_itc,
                        ]),
                      )}
                    </MetadataListItem>
                    <MetadataListItem label="Credit brought in">
                      {formatInr(
                        addMoneyStrings([
                          openingApplied?.igst,
                          openingApplied?.cgst,
                          openingApplied?.sgst,
                        ]),
                      )}
                    </MetadataListItem>
                    <MetadataListItem label="Credit left for next month">
                      {formatInr(
                        addMoneyStrings([
                          utilization?.closing_itc_igst,
                          utilization?.closing_itc_cgst,
                          utilization?.closing_itc_sgst,
                        ]),
                      )}
                    </MetadataListItem>
                  </MetadataList>
                </VStack>
              )}

              <TextLines title="About your money (no effect on GST)" lines={moneyNotes} />
              <TextLines title="Notes" lines={otherNotes} />

              {compiledFiling && (
                <VStack gap={2}>
                  <Text type="supporting" color="secondary">
                    Signing method for your business:{' '}
                    {isCorp
                      ? 'Director USB Key (mandatory for companies & LLPs)'
                      : 'Phone OTP (allowed for solo founders & partnerships)'}
                  </Text>
                  <CADetailsDisclosure details={buildCaDetails(compiledFiling)} />
                </VStack>
              )}

              <Collapsible
                key={`opening-${activeReturnPeriod}`}
                defaultIsOpen={hasOpeningCredit}
                trigger={<Text weight="medium">Do you have GST credit left from last month?</Text>}>
                <VStack gap={3} paddingBlockStart={2}>
                  <Text color="secondary" type="supporting">
                    Copy the leftover IGST, CGST and SGST credit from gst.gov.in. Lemon saves it for
                    this month and uses it before you pay cash.
                  </Text>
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
                      isDisabled={isLoading}
                      onClick={() => void saveAndRecalculateOpeningLedger()}
                    />
                    {openingLedgerDirty && (
                      <Text type="supporting" color="secondary">
                        Unsaved changes. Save to update your figures.
                      </Text>
                    )}
                  </HStack>
                </VStack>
              </Collapsible>

              {compiledFiling?.has_sales_data === false && ordersTotalCount === 0 && (
                <CheckboxInput
                  label="This is a Nil return — no sales were uploaded for this month"
                  value={nilReturnConfirmed}
                  onChange={setNilReturnConfirmed}
                />
              )}

              {isConfirmed && compiledFiling ? (
                <Banner
                  status={isBlocked ? 'error' : isCleanVerified ? 'success' : 'warning'}
                  collapsible={false}
                  title={
                    isBlocked
                      ? 'The files are not ready. Fix the problem shown at the top of this step.'
                      : isCleanVerified
                        ? `Your files for ${monthLabel} are ready`
                        : `Draft files for ${monthLabel} are ready. Some items still need a check.`
                  }
                />
              ) : (
                <>
                  <CheckboxInput
                    label={
                      isSampleMode
                        ? 'I have checked these sample figures'
                        : 'I have checked these figures and they are right'
                    }
                    value={confirmStage}
                    onChange={setConfirmStage}
                  />
                  <HStack>
                    <Button
                      label={
                        isSampleMode ? 'Confirm & prepare sample files' : 'Confirm & prepare GST files'
                      }
                      variant="primary"
                      isLoading={isLoading}
                      onClick={() => void confirmAndPrepareFiling()}
                    />
                  </HStack>
                </>
              )}

              <Divider />

              <VStack gap={2}>
                <HStack>
                  <Button
                    label="Download Complete CA Audit Pack (.zip)"
                    variant={isConfirmed && !isBlocked ? 'primary' : 'secondary'}
                    isLoading={isLoading}
                    isDisabled={!activeGstin}
                    onClick={() => void downloadCompleteAuditPack()}
                  />
                </HStack>
                <Text type="supporting" color="secondary">
                  One file with everything your CA needs: both GST returns, the supplier credit
                  check, TDS statements, the Tally file, your original bills and a summary of the
                  ROC Deadline Tracker & CA Audit Data Room.
                </Text>
                <Collapsible
                  defaultIsOpen={false}
                  trigger={<Text weight="medium">Download single files instead</Text>}>
                  <VStack gap={2} paddingBlockStart={2}>
                    <HStack gap={2} wrap="wrap">
                    <Button
                      label="GSTR-1 Offline JSON"
                      variant="secondary"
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
                      variant="secondary"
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
                      label="Supplier credit check (CSV)"
                      variant="secondary"
                      size="sm"
                      onClick={() => void downloadCAPack('gstr2b_csv')}
                    />
                    </HStack>
                    <Text type="supporting" color="secondary">
                      {TALLY_IMPORT_HINT}
                    </Text>
                  </VStack>
                </Collapsible>
              </VStack>
            </VStack>
          )}
        </Step>
      </Stepper>
    </VStack>
  );
}
