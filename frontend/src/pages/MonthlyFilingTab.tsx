import {useEffect, useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Divider} from '@astryxdesign/core/Divider';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {Icon} from '@astryxdesign/core/Icon';
import {List, ListItem} from '@astryxdesign/core/List';
import {SegmentedControl, SegmentedControlItem} from '@astryxdesign/core/SegmentedControl';
import {HStack, StackItem, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Heading, Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {DocumentTextIcon} from '@heroicons/react/24/outline';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {apiGet, apiPost, triggerTextDownload} from '../lib/api';
import {
  addMoneyStrings,
  formatInr,
  getDefaultRealReturnPeriod,
  getTodayIsoDate,
  isCorporateEntity,
} from '../lib/constants';
import type {
  BrandProfile,
  FounderInboxResponse,
  NavDestination,
  WorkspaceStateResponse,
} from '../lib/types';

interface MonthlyFilingTabProps {
  profile: BrandProfile;
  workspace: WorkspaceStateResponse;
  inbox: FounderInboxResponse;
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

export function MonthlyFilingTab({
  profile,
  workspace,
  inbox,
  onJumpToNav,
  onDropFiles,
}: MonthlyFilingTabProps) {
  const showToast = useToast();
  const fileRef = useRef<HTMLInputElement | null>(null);
  const [activeStep, setActiveStep] = useState(0);
  const [step1Summary, setStep1Summary] = useState('');
  const [step2Summary, setStep2Summary] = useState('');
  const [bundle, setBundle] = useState<GspSampleBundle | null>(null);
  const [imsRecords, setImsRecords] = useState<ImsRecord[]>([]);
  const [imsSummary, setImsSummary] = useState<{
    recomputed_2b_net_itc?: string;
    held_pending_itc?: string;
    table_4d1_ineligible_itc?: string;
    plain_english_summary?: string;
  } | null>(null);
  const [prepSummary, setPrepSummary] = useState<{
    total_cash_payable?: string;
    table_4a5_eligible?: string;
    table_4a3_rcm?: string;
    gstr1a_required?: boolean;
    plain_english_summary?: string;
    auth_guidance?: string;
  } | null>(null);
  const [stagedNote, setStagedNote] = useState('');
  const [confirmStage, setConfirmStage] = useState(false);
  const [isLoading, setIsLoading] = useState(false);

  const isCorp = isCorporateEntity(profile.entity_type);
  const authMode: 'dsc_class3' | 'evc_otp' = isCorp ? 'dsc_class3' : 'evc_otp';
  const isSampleMode = workspace.seeded;
  const activeGstin = isSampleMode
    ? profile.brand_gstin || bundle?.taxpayer_gstin || '27AABCL1234C1Z4'
    : profile.brand_gstin.trim();
  const activeReturnPeriod = isSampleMode
    ? bundle?.return_period || '122026'
    : workspace.latest_gstr2b_recon?.return_period || getDefaultRealReturnPeriod();
  const activeAsOfDate = isSampleMode ? bundle?.as_of_date || '2026-12-15' : getTodayIsoDate();
  const hasActivity =
    workspace.total_bills > 0 ||
    workspace.latest_sales_recon !== null ||
    workspace.latest_gstr2b_recon !== null;

  useEffect(() => {
    setImsSummary(null);
    setPrepSummary(null);
    setStagedNote('');
    setStep1Summary('');
    setStep2Summary('');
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
        ? `${workspace.auto_verified_bills_count} of ${workspace.total_bills} bills ready · ${workspace.books_balanced ? 'Books balanced' : 'Check needed'}`
        : 'No activity added yet (Nil return preview)',
    );
    if (imsRecords.length > 0 && activeGstin) {
      await recomputeIms(imsRecords);
    } else {
      setImsSummary(null);
    }
    setActiveStep(1);
  }

  async function goToStep3() {
    if (!isSampleMode && !activeGstin) {
      setStep2Summary(`${imsRecords.length} supplier bill(s)`);
      setPrepSummary(null);
      setActiveStep(2);
      return;
    }
    const ims = imsRecords.length > 0 ? await recomputeIms(imsRecords) : null;
    setStep2Summary(
      ims
        ? `${formatInr(ims.recomputed_2b_net_itc)} safe credit confirmed`
        : `${imsRecords.length} supplier bill(s)`,
    );
    setIsLoading(true);
    const res = await apiPost<{
      gstr1a_required?: boolean;
      gstr3b_utilization?: {
        total_cash_payable?: string;
        table_4a5_eligible_itc?: string;
        table_4a3_rcm_itc?: string;
      };
      auth_routing?: {plain_english_guidance?: string};
      plain_english_summary?: string;
    }>('/api/v1/gsp/prepare-returns', {
      taxpayer_gstin: activeGstin,
      brand_name: profile.brand_name,
      entity_type: profile.entity_type,
      return_period: activeReturnPeriod,
      as_of_date: activeAsOfDate,
      aato_inr: profile.prior_fy_turnover_inr || (isSampleMode ? '15000000.00' : '0.00'),
      auth_mode: authMode,
      outward_lines: isSampleMode ? bundle?.outward_lines || [] : [],
      late_adjustments: isSampleMode ? bundle?.late_adjustments || [] : [],
      rcm_taxable_value: isSampleMode ? bundle?.rcm_taxable_value || '0.00' : '0.00',
      rcm_igst: isSampleMode
        ? bundle?.rcm_igst || '0.00'
        : workspace.verified_rcm_igst_payable || '0.00',
      ims_records: imsRecords,
    });
    setIsLoading(false);
    setPrepSummary({
      total_cash_payable: res.data.gstr3b_utilization?.total_cash_payable ?? '0.00',
      table_4a5_eligible: res.data.gstr3b_utilization?.table_4a5_eligible_itc ?? '0.00',
      table_4a3_rcm: res.data.gstr3b_utilization?.table_4a3_rcm_itc ?? '0.00',
      gstr1a_required: Boolean(res.data.gstr1a_required),
      plain_english_summary: res.data.plain_english_summary || '',
      auth_guidance: res.data.auth_routing?.plain_english_guidance || '',
    });
    setActiveStep(2);
  }

  async function stageReturn() {
    if (!isSampleMode && !activeGstin) {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup → Business Details before staging a GST return.',
        type: 'error',
        uniqueID: 'gsp-gstin-required',
      });
      return;
    }
    if (!confirmStage) {
      showToast({
        body: 'Tick the confirmation box before staging your GST return.',
        type: 'error',
        uniqueID: 'gsp-confirm-err',
      });
      return;
    }
    setIsLoading(true);
    const res = await apiPost<{
      mode?: string;
      arn_or_reference_id?: string;
      plain_english_summary?: string;
      error?: string;
    }>('/api/v1/gsp/stage-or-file', {
      return_type: 'gstr3b',
      explicit_founder_approval: true,
      execute_live: false,
      taxpayer_gstin: activeGstin,
      brand_name: profile.brand_name,
      entity_type: profile.entity_type,
      return_period: activeReturnPeriod,
      as_of_date: activeAsOfDate,
      aato_inr: profile.prior_fy_turnover_inr || (isSampleMode ? '15000000.00' : '0.00'),
      auth_mode: authMode,
      outward_lines: isSampleMode ? bundle?.outward_lines || [] : [],
      late_adjustments: isSampleMode ? bundle?.late_adjustments || [] : [],
      rcm_taxable_value: isSampleMode ? bundle?.rcm_taxable_value || '0.00' : '0.00',
      rcm_igst: isSampleMode
        ? bundle?.rcm_igst || '0.00'
        : workspace.verified_rcm_igst_payable || '0.00',
      ims_records: imsRecords,
    });
    setIsLoading(false);
    setStagedNote(
      res.data.plain_english_summary ||
        res.error ||
        `Return prepared (${res.data.arn_or_reference_id || 'Sandbox'}).`,
    );
    showToast({
      body: res.data.plain_english_summary || 'Return staged safely.',
      type: res.ok ? 'info' : 'error',
      uniqueID: 'gsp-staged',
    });
  }

  async function downloadCAPack(format: 'tally_xml' | 'zoho_csv' | 'gstr2b_csv' | 'gstr3b_json') {
    if (
      !isSampleMode &&
      !activeGstin &&
      (format === 'gstr2b_csv' || format === 'gstr3b_json')
    ) {
      showToast({
        body: 'Add your 15-digit GSTIN in Setup → Business Details first.',
        type: 'error',
        uniqueID: 'filing-ca-gstin-err',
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
                  description={`Total verified GST credit: ${formatInr(inbox.snapshot.bills_credit_safe_inr)}.`}
                />
              )}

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
                          onClick={() => void goToStep3()}
                        />
                      </HStack>
                    }
                  />
                </VStack>
              ) : (
                <VStack gap={4}>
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
                      onClick={() => void goToStep3()}
                    />
                  </HStack>
                </VStack>
              )}
            </VStack>
          )}
        </Step>

        <Step step={2} label="3. Stage GST return or send to CA" isDisabled={2 > activeStep}>
          {activeStep === 2 && (
            <VStack gap={4} paddingBlockEnd={2}>
              {!isSampleMode && !activeGstin && (
                <Banner
                  status="warning"
                  collapsible={false}
                  title="Add your 15-digit GSTIN to prepare a return"
                  description="Enter your GSTIN in Setup → Business Details so Lemon can compute and stage your real GST return."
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

              {prepSummary && (
                <VStack gap={2}>
                  <Heading level={4}>
                    Estimated cash tax to pay: {formatInr(prepSummary.total_cash_payable)}
                  </Heading>
                  <Text color="secondary">
                    Safe purchase credit used: {formatInr(prepSummary.table_4a5_eligible)} · Foreign
                    software pass-through: {formatInr(prepSummary.table_4a3_rcm)}
                  </Text>
                  <Text type="supporting" color="secondary">
                    Signing method for your business:{' '}
                    {isCorp
                      ? 'Director USB Key (mandatory for companies & LLPs)'
                      : 'Phone OTP (allowed for solo founders & partnerships)'}
                  </Text>
                  <CADetailsDisclosure
                    details={`${prepSummary.plain_english_summary || ''} ${prepSummary.auth_guidance || ''}`}
                  />
                </VStack>
              )}

              <CheckboxInput
                label="I confirm these monthly figures and want to stage a sandbox GST return draft"
                value={confirmStage}
                onChange={setConfirmStage}
              />

              <HStack gap={2} wrap="wrap">
                <Button
                  label="Stage safe GST draft"
                  variant="primary"
                  isLoading={isLoading}
                  onClick={() => void stageReturn()}
                />
              </HStack>

              {stagedNote && (
                <Banner status="info" collapsible={false} title="Draft status" description={stagedNote} />
              )}

              <Divider />

              <VStack gap={2}>
                <Text weight="medium">Or send clean accounting files to your CA</Text>
                <HStack gap={2} wrap="wrap">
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
                  <Button
                    label="GSTR-3B Summary"
                    variant="secondary"
                    size="sm"
                    onClick={() => void downloadCAPack('gstr3b_json')}
                  />
                </HStack>
              </VStack>
            </VStack>
          )}
        </Step>
      </Stepper>
    </VStack>
  );
}
