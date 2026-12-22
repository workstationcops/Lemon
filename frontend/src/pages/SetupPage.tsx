import {Suspense, lazy, useEffect, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Divider} from '@astryxdesign/core/Divider';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Icon} from '@astryxdesign/core/Icon';
import {
  HStack,
  Layout,
  LayoutContent,
  LayoutPanel,
  VStack,
} from '@astryxdesign/core/Layout';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {Switch} from '@astryxdesign/core/Switch';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useMediaQuery} from '@astryxdesign/core/hooks';
import {useToast} from '@astryxdesign/core/Toast';
import {
  ArrowLeftIcon,
  BuildingOffice2Icon,
  BriefcaseIcon,
  LinkIcon,
  SwatchIcon,
} from '@heroicons/react/24/outline';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {QuitLemonSection} from '../features/setup/QuitLemonSection';
import {
  apiGet,
  apiPost,
  downloadCompleteCAAuditPack,
  downloadWorkspaceBackup,
  restoreWorkspaceBackup,
  triggerTextDownload,
} from '../lib/api';
import {
  ENTITY_TYPE_OPTIONS,
  INDIAN_STATES,
  TURNOVER_PRESETS,
  getCurrentReturnPeriod,
  isCorporateEntity,
} from '../lib/constants';
import type {
  BrandProfile,
  CAAuditPackDownloadResult,
  EntityType,
  SetupSection,
  WorkspaceBackupDownloadResult,
  WorkspaceCompaniesResponse,
  WorkspaceRestoreResponse,
  WorkspaceStateResponse,
} from '../lib/types';

const GmailConnectSection = lazy(() =>
  import('../features/setup/GmailConnectSection').then((m) => ({
    default: m.GmailConnectSection,
  })),
);
const ShopifyConnectSection = lazy(() =>
  import('../features/setup/ShopifyConnectSection').then((m) => ({
    default: m.ShopifyConnectSection,
  })),
);
const BankingConnectSection = lazy(() =>
  import('../features/setup/BankingConnectSection').then((m) => ({
    default: m.BankingConnectSection,
  })),
);
const AISection = lazy(() =>
  import('../features/setup/AISection').then((m) => ({
    default: m.AISection,
  })),
);
const MarketplacesConnectSection = lazy(() =>
  import('../features/setup/MarketplacesConnectSection').then((m) => ({
    default: m.MarketplacesConnectSection,
  })),
);

interface SetupPageProps {
  activeSection: SetupSection;
  profile: BrandProfile;
  workspace: WorkspaceStateResponse;
  colorMode: 'light' | 'dark';
  activeReturnPeriod: string;
  companiesData: WorkspaceCompaniesResponse | null;
  onChangeSection: (section: SetupSection) => void;
  onChangeColorMode: (mode: 'light' | 'dark') => void;
  onChangeReturnPeriod: (period: string) => void;
  onOpenCompanySwitcher: () => void;
  onMutated: () => Promise<void>;
  onWorkspaceReplaced: () => Promise<void>;
}

const NAV_SECTIONS: Array<{
  id: SetupSection;
  label: string;
  icon: typeof BuildingOffice2Icon;
}> = [
  {id: 'business', label: 'Your Business', icon: BuildingOffice2Icon},
  {id: 'connections', label: 'Connected Accounts', icon: LinkIcon},
  {id: 'ca', label: 'My CA / CS', icon: BriefcaseIcon},
  {id: 'preferences', label: 'Backup, Appearance & Sample', icon: SwatchIcon},
];

export function SetupPage({
  activeSection,
  profile,
  workspace,
  colorMode,
  activeReturnPeriod,
  companiesData,
  onChangeSection,
  onChangeColorMode,
  onChangeReturnPeriod,
  onOpenCompanySwitcher,
  onMutated,
  onWorkspaceReplaced,
}: SetupPageProps) {
  const showToast = useToast();
  const isNarrow = useMediaQuery('(max-width: 767px)');
  const [mobileShowContent, setMobileShowContent] = useState(false);
  const derivedAuditPeriod = activeReturnPeriod || getCurrentReturnPeriod();
  const auditPeriodTouchedRef = useRef(false);
  const restoreInputRef = useRef<HTMLInputElement | null>(null);
  const companyCount = companiesData?.companies.length ?? 1;
  const activeCompanyId = companiesData?.active_company_id || profile.brand_id || 'default';
  const activeCompanyGstins = companiesData?.gstins_by_company?.[activeCompanyId] ?? [];

  // Business form state
  const [brandName, setBrandName] = useState(profile.brand_name);
  const [brandState, setBrandState] = useState(profile.brand_state);
  const [gstin, setGstin] = useState(profile.brand_gstin);
  const [entityType, setEntityType] = useState<EntityType>(profile.entity_type);
  const [turnover, setTurnover] = useState(profile.prior_fy_turnover_inr || '1200000.00');
  const [gstinCheck, setGstinCheck] = useState<{
    type: 'success' | 'error';
    message: string;
  } | null>(null);

  // CA / CS handoff state
  const [caName, setCaName] = useState(workspace.seeded ? 'Rohan Mehta & Co.' : '');
  const [caRole, setCaRole] = useState<'statutory_auditor_ca' | 'company_secretary_cs'>(
    'statutory_auditor_ca',
  );
  const [caNote, setCaNote] = useState('');
  const [caSha, setCaSha] = useState('');
  const [auditPeriod, setAuditPeriod] = useState(derivedAuditPeriod);
  const [auditPackResult, setAuditPackResult] = useState<CAAuditPackDownloadResult | null>(
    null,
  );

  const [isBusy, setIsBusy] = useState(false);
  const [isBackupBusy, setIsBackupBusy] = useState(false);
  const [backupResult, setBackupResult] = useState<WorkspaceBackupDownloadResult | null>(null);
  const [restoreChecksum, setRestoreChecksum] = useState('');
  const [pendingRestoreFile, setPendingRestoreFile] = useState<File | null>(null);
  const [isRestoreBusy, setIsRestoreBusy] = useState(false);
  const [restoreResult, setRestoreResult] = useState<WorkspaceRestoreResponse | null>(null);
  const [restoreError, setRestoreError] = useState('');

  useEffect(() => {
    setBrandName(profile.brand_name);
    setBrandState(profile.brand_state);
    setGstin(profile.brand_gstin);
    setEntityType(profile.entity_type);
    setTurnover(profile.prior_fy_turnover_inr || '1200000.00');
  }, [profile]);

  useEffect(() => {
    setCaName(workspace.seeded ? 'Rohan Mehta & Co.' : '');
  }, [workspace.seeded]);

  useEffect(() => {
    auditPeriodTouchedRef.current = false;
    setAuditPeriod(derivedAuditPeriod);
    setAuditPackResult(null);
  }, [workspace.seeded, workspace.active_company_id]);

  useEffect(() => {
    auditPeriodTouchedRef.current = false;
    setAuditPeriod(activeReturnPeriod || getCurrentReturnPeriod());
  }, [activeReturnPeriod]);

  async function validateGstinInline(raw: string) {
    const clean = raw.trim().toUpperCase();
    setGstin(clean);
    if (!clean || clean.length < 15) {
      setGstinCheck(null);
      return;
    }
    const res = await apiGet<{valid?: boolean; state_name?: string; error?: string}>(
      `/api/v1/gst/validate-gstin/${encodeURIComponent(clean)}`,
    );
    setGstinCheck(
      res.data.valid
        ? {type: 'success', message: `Valid GSTIN (${res.data.state_name || 'Verified'}).`}
        : {type: 'error', message: res.data.error || 'Invalid GSTIN checksum.'},
    );
  }

  async function saveBusinessProfile() {
    if (!brandName.trim()) {
      showToast({body: 'Please enter a brand name.', type: 'error', uniqueID: 'prof-name-err'});
      return;
    }
    setIsBusy(true);
    const res = await apiPost<{error?: string}>('/api/v1/workspace/profile', {
      brand_name: brandName.trim(),
      brand_state: brandState,
      brand_gstin: gstin.trim().toUpperCase(),
      entity_type: entityType,
      prior_fy_turnover_inr: turnover,
    });
    setIsBusy(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not update business details.',
        type: 'error',
        uniqueID: 'prof-save-err',
      });
      return;
    }
    showToast({body: 'Business details saved.', type: 'info', uniqueID: 'prof-save-ok'});
    await onMutated();
  }

  async function downloadCAPack(format: 'tally_xml' | 'zoho_csv' | 'gstr2b_csv' | 'gstr3b_json') {
    const isSample = workspace.seeded;
    const activeGstin = isSample
      ? profile.brand_gstin || '27AABCL1234C1Z4'
      : profile.brand_gstin.trim();
    if (!isSample && !activeGstin && (format === 'gstr2b_csv' || format === 'gstr3b_json')) {
      showToast({
        body: 'Add your 15-digit GSTIN in Your Business first before exporting GST portal files.',
        type: 'error',
        uniqueID: 'setup-ca-gstin-err',
      });
      return;
    }
    setIsBusy(true);
    const res = await apiPost<{filename?: string; content?: string; mime_type?: string; error?: string}>(
      '/api/v1/export/ca-pack',
      {
        export_format: format,
        use_workspace_books: true,
        company_name: profile.brand_name,
        brand_state: profile.brand_state,
        brand_gstin: activeGstin,
        return_period: activeReturnPeriod || getCurrentReturnPeriod(),
      },
    );
    setIsBusy(false);
    if (!res.ok || !res.data.content) {
      showToast({
        body: res.error || 'Add and verify your bills first before exporting.',
        type: 'error',
        uniqueID: 'setup-ca-err',
      });
      return;
    }
    triggerTextDownload(
      res.data.filename || `lemon_${format}.txt`,
      res.data.content,
      res.data.mime_type || 'text/plain',
    );
    showToast({body: `Downloaded ${res.data.filename}.`, type: 'info', uniqueID: 'setup-ca-ok'});
  }

  async function downloadCompleteAuditPack() {
    const cleanPeriod = auditPeriod.trim();
    if (!/^(0[1-9]|1[0-2])\d{4}$/.test(cleanPeriod)) {
      showToast({
        body: `Enter a valid return period in MMYYYY format (for example ${getCurrentReturnPeriod()}).`,
        type: 'error',
        uniqueID: 'setup-audit-period-err',
      });
      return;
    }
    setIsBusy(true);
    const res = await downloadCompleteCAAuditPack(cleanPeriod, profile.brand_id || undefined);
    setIsBusy(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not build the Complete CA Audit Pack ZIP.',
        type: 'error',
        uniqueID: 'setup-audit-pack-err',
      });
      return;
    }
    setAuditPackResult(res);
    showToast({
      body: `Downloaded ${res.filename} (${res.filesCount} files).`,
      type: 'info',
      uniqueID: 'setup-audit-pack-ok',
    });
  }

  async function packageDataRoom() {
    setIsBusy(true);
    const res = await apiPost<{
      bundle_sha256?: string;
      plain_english_summary?: string;
      error?: string;
    }>('/api/v1/roc/ca-handoff', {
      brand_name: profile.brand_name,
      entity_type: profile.entity_type,
      fy_label: 'FY 2025-26',
      practitioner_name: caName.trim() || 'Your CA / CS',
      practitioner_role: caRole,
      engagement_scope: 'Monthly GST, Books Review & Annual Filings',
      platform_commission_pct: '0.00',
      referral_fee_inr: '0.00',
      direct_engagement_and_billing: true,
      include_workspace_books: true,
      persist_audit: true,
    });
    setIsBusy(false);
    setCaNote(res.data.plain_english_summary || res.error || 'Data room packaged cleanly.');
    setCaSha(res.data.bundle_sha256 || '');
    await onMutated();
  }

  async function seedSampleBrand() {
    setIsBusy(true);
    await apiPost('/api/v1/workspace/seed-sample', {});
    setIsBusy(false);
    showToast({body: 'Sample clothing brand loaded.', type: 'info', uniqueID: 'setup-seed'});
    await onWorkspaceReplaced();
  }

  async function resetWorkspace() {
    setIsBusy(true);
    await apiPost('/api/v1/workspace/reset', {});
    setIsBusy(false);
    showToast({body: 'Workspace cleared cleanly.', type: 'info', uniqueID: 'setup-reset'});
    await onWorkspaceReplaced();
  }

  async function handleDownloadBackup() {
    setIsBackupBusy(true);
    setBackupResult(null);
    const res = await downloadWorkspaceBackup();
    setIsBackupBusy(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not download a workspace backup right now.',
        type: 'error',
        uniqueID: 'backup-dl-err',
      });
      return;
    }
    setBackupResult(res);
    showToast({
      body: `Downloaded ${res.filename}.`,
      type: 'info',
      uniqueID: 'backup-dl-ok',
    });
  }

  async function confirmRestoreBackup() {
    if (!pendingRestoreFile) {
      return;
    }
    setIsRestoreBusy(true);
    setRestoreError('');
    setRestoreResult(null);
    const res = await restoreWorkspaceBackup(pendingRestoreFile, restoreChecksum);
    setIsRestoreBusy(false);
    if (!res.ok || res.data.status !== 'restored') {
      const message =
        res.error ||
        res.data.error ||
        'Could not restore that backup. Check the ZIP file and try again.';
      setRestoreError(message);
      setPendingRestoreFile(null);
      showToast({body: message, type: 'error', uniqueID: 'restore-err'});
      return;
    }
    setRestoreResult(res.data);
    setPendingRestoreFile(null);
    setRestoreChecksum('');
    showToast({
      body: 'Workspace restored cleanly from backup.',
      type: 'info',
      uniqueID: 'restore-ok',
    });
    await onWorkspaceReplaced();
  }

  function renderPanelContent() {
    if (activeSection === 'business') {
      return (
        <VStack gap={5} maxWidth={640}>
          <VStack gap={1}>
            <Heading level={2}>Your Business</Heading>
            <Text color="secondary">
              Set this up once — Lemon uses it automatically for tax slabs, invoices, and filing
              dates.
            </Text>
          </VStack>

          <FormLayout>
            <TextInput label="Brand or store name" value={brandName} onChange={setBrandName} />
            <Selector
              label="Home state"
              options={INDIAN_STATES}
              value={brandState}
              onChange={(v) => v && setBrandState(v)}
            />
            <TextInput
              label="GST number (GSTIN)"
              isOptional
              placeholder="Leave blank if not GST registered yet"
              value={gstin}
              onChange={(v) => void validateGstinInline(v)}
              status={gstinCheck ?? undefined}
            />
            <Selector
              label="Business structure"
              options={ENTITY_TYPE_OPTIONS.map((o) => ({
                value: o.value,
                label: o.label,
                description: o.description,
              }))}
              value={entityType}
              onChange={(v) => v && setEntityType(v as EntityType)}
            />
            <Selector
              label="Approximate yearly sales"
              options={TURNOVER_PRESETS}
              value={turnover}
              onChange={(v) => v && setTurnover(v)}
            />
          </FormLayout>

          <HStack>
            <Button
              label="Save business details"
              variant="primary"
              isLoading={isBusy}
              onClick={() => void saveBusinessProfile()}
            />
          </HStack>

          <Divider />

          <VStack gap={2}>
            <Heading level={4}>Companies & State GSTINs</Heading>
            <Text color="secondary">
              {companyCount} registered {companyCount === 1 ? 'company' : 'companies'} ·{' '}
              {activeCompanyGstins.length} state GSTIN
              {activeCompanyGstins.length === 1 ? '' : 's'} for {profile.brand_name}.
            </Text>
            <HStack>
              <Button
                label="Switch or manage companies & GSTINs"
                variant="secondary"
                onClick={onOpenCompanySwitcher}
              />
            </HStack>
          </VStack>
        </VStack>
      );
    }

    if (activeSection === 'connections') {
      return (
        <Suspense fallback={<RouteLoader label="Loading connections…" />}>
          <VStack gap={4} maxWidth={720}>
            <VStack gap={1}>
              <Heading level={2}>Connected Accounts</Heading>
              <Text color="secondary">
                Pull bills from Gmail, check Shopify tax categories, or upload bank statements.
              </Text>
            </VStack>

            <GmailConnectSection profile={profile} isSampleMode={workspace.seeded} onSynced={onMutated} />
            <ShopifyConnectSection profile={profile} isSampleMode={workspace.seeded} onSynced={onMutated} />
            <BankingConnectSection profile={profile} isSampleMode={workspace.seeded} onUpdated={onMutated} />
            <MarketplacesConnectSection profile={profile} />
            <AISection />
          </VStack>
        </Suspense>
      );
    }

    if (activeSection === 'ca') {
      return (
        <VStack gap={5} maxWidth={680}>
          <VStack gap={1}>
            <Heading level={2}>My CA / CS</Heading>
            <Text color="secondary">
              Download clean accounting exports or prepare a verified yearly handoff package with
              ₹0 platform commission.
            </Text>
          </VStack>

          <VStack gap={3}>
            <Heading level={4}>Complete CA Audit Pack (.zip)</Heading>
            <Text color="secondary">
              One SHA-256-verified ZIP for your CA or CS with GSTR-1 &amp; GSTR-3B offline JSONs,
              GSTR-2B reconciliation, Sales/RTO/COD/Razorpay &amp; Purchase registers, TDS 26Q
              working CSV, Tally Prime XML, balanced Trial Balance, stored original bills, and
              the SHA-256 MANIFEST.txt.
            </Text>
            <HStack gap={2} wrap="wrap" vAlign="end">
              <TextInput
                label="Return period (MMYYYY)"
                placeholder={'e.g. ' + getCurrentReturnPeriod()}
                value={auditPeriod}
                onChange={(val) => {
                  auditPeriodTouchedRef.current = true;
                  setAuditPeriod(val);
                  const cleaned = val.trim();
                  if (/^(0[1-9]|1[0-2])\d{4}$/.test(cleaned)) {
                    onChangeReturnPeriod(cleaned);
                  }
                }}
              />
              <Button
                label="Download Complete CA Audit Pack (.zip)"
                variant="primary"
                isLoading={isBusy}
                onClick={() => void downloadCompleteAuditPack()}
              />
            </HStack>
            {auditPackResult && (
              <VStack gap={2}>
                <Banner
                  status={auditPackResult.filingReady ? 'success' : 'info'}
                  collapsible={false}
                  title={`Downloaded ${auditPackResult.filename}`}
                  description={`${auditPackResult.filesCount} files included · ${
                    auditPackResult.filingReady ? 'Filing ready' : 'Review items noted in MANIFEST'
                  } · ${auditPackResult.safeEndState}`}
                />
                <CADetailsDisclosure
                  details={`Filename: ${auditPackResult.filename} | Files: ${auditPackResult.filesCount} | Filing ready: ${auditPackResult.filingReady ? 'Yes' : 'No'} | SHA-256: ${auditPackResult.sha256}`}
                />
              </VStack>
            )}
          </VStack>

          <Divider />

          <VStack gap={2}>
            <Heading level={4}>Monthly accounting files</Heading>
            <HStack gap={2} wrap="wrap">
              <Button
                label="Tally Prime XML"
                variant="primary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void downloadCAPack('tally_xml')}
              />
              <Button
                label="Zoho Books CSV"
                variant="secondary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void downloadCAPack('zoho_csv')}
              />
              <Button
                label="Portal Match CSV"
                variant="secondary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void downloadCAPack('gstr2b_csv')}
              />
              <Button
                label="GSTR-3B Summary"
                variant="secondary"
                size="sm"
                isLoading={isBusy}
                onClick={() => void downloadCAPack('gstr3b_json')}
              />
            </HStack>
          </VStack>

          <Divider />

          <VStack gap={3}>
            <Heading level={4}>ROC Deadline Tracker & CA Audit Data Room (0% commission)</Heading>
            <Text color="secondary">
              Lemon tracks MCA/ROC deadlines and prepares your SHA-256-verified CA Audit Data
              Room. Lemon does not file forms directly on the MCA portal — share the ZIP with
              your independent CA or CS.
            </Text>
            <FormLayout>
              <TextInput
                label="Your CA or Company Secretary's name"
                placeholder="e.g. Sharma & Associates"
                value={caName}
                onChange={setCaName}
              />
              <Selector
                label="Practitioner role"
                options={[
                  {value: 'statutory_auditor_ca', label: 'Chartered Accountant (CA)'},
                  {value: 'company_secretary_cs', label: 'Company Secretary (CS)'},
                ]}
                value={caRole}
                onChange={(v) =>
                  v && setCaRole(v as 'statutory_auditor_ca' | 'company_secretary_cs')
                }
              />
            </FormLayout>

            <HStack>
              <Button
                label="Package verified books for my CA"
                variant="secondary"
                isLoading={isBusy}
                onClick={() => void packageDataRoom()}
              />
            </HStack>

            {caNote && (
              <Banner
                status="success"
                collapsible={false}
                title="Data room ready"
                description={caNote}
              />
            )}

            <CADetailsDisclosure
              details={
                `Entity: ${isCorporateEntity(profile.entity_type) ? 'Corporate / LLP' : 'Non-corporate'} | ` +
                `Verified bills attached: ${workspace.auto_verified_bills_count}` +
                (caSha ? ` | Bundle SHA-256: ${caSha}` : '')
              }
            />
          </VStack>
        </VStack>
      );
    }

    return (
      <VStack gap={5} maxWidth={640}>
        <VStack gap={1}>
          <Heading level={2}>Backup, Appearance & Sample</Heading>
          <Text color="secondary">
            Adjust how Lemon looks or load a sample clothing brand to test workflows safely.
          </Text>
        </VStack>

        <Switch
          label="Dark mode"
          description="Use dark neutral colors instead of the crisp light paper surface."
          value={colorMode === 'dark'}
          onChange={(checked) => onChangeColorMode(checked ? 'dark' : 'light')}
        />

        <Divider />

        <VStack gap={3}>
          <Heading level={4}>Backup & Restore Workspace</Heading>
          <Text color="secondary">
            {'Save a verified offline ZIP copy of all companies, bills, sales, and audit history — or restore from an earlier backup.'}
          </Text>
          <TextInput
            label="Expected SHA-256 checksum (optional)"
            isOptional
            placeholder="Paste SHA-256 to verify before restoring"
            value={restoreChecksum}
            onChange={setRestoreChecksum}
          />
          <HStack gap={2} wrap="wrap">
            <Button
              label="Download Backup (.zip)"
              variant="primary"
              isLoading={isBackupBusy}
              onClick={() => void handleDownloadBackup()}
            />
            <Button
              label="Restore from Backup (.zip)"
              variant="secondary"
              isLoading={isRestoreBusy}
              onClick={() => restoreInputRef.current?.click()}
            />
          </HStack>
          <input
            ref={restoreInputRef}
            type="file"
            accept=".zip"
            hidden
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) {
                setRestoreError('');
                setRestoreResult(null);
                setPendingRestoreFile(file);
              }
              e.target.value = '';
            }}
          />
          {backupResult && (
            <VStack gap={2}>
              <Banner
                status="success"
                collapsible={false}
                title={`Downloaded ${backupResult.filename}`}
                description="Verified offline ZIP copy saved to your computer."
              />
              <CADetailsDisclosure
                details={`Filename: ${backupResult.filename} | ZIP SHA-256: ${backupResult.zipSha256} | DB SHA-256: ${backupResult.dbSha256} | Schema version: ${backupResult.schemaVersion}`}
              />
            </VStack>
          )}
          {restoreError && (
            <Banner
              status="error"
              collapsible={false}
              title="Could not restore backup"
              description={restoreError}
            />
          )}
          {restoreResult && (
            <VStack gap={2}>
              <Banner
                status="success"
                collapsible={false}
                title="Workspace restored from backup"
                description={`Restored ${restoreResult.counts?.companies ?? 0} compan${
                  (restoreResult.counts?.companies ?? 0) === 1 ? 'y' : 'ies'
                }, ${restoreResult.counts?.purchase_bills ?? 0} saved bill(s), integrity check ${
                  restoreResult.integrity_check || 'ok'
                }.`}
              />
              <CADetailsDisclosure
                details={`ZIP SHA-256: ${restoreResult.zip_sha256 || ''} | Restored DB SHA-256: ${
                  restoreResult.restored_db_sha256 || restoreResult.db_sha256 || ''
                } | Schema version: ${restoreResult.schema_version ?? ''} | Integrity: ${
                  restoreResult.integrity_check || ''
                }`}
              />
            </VStack>
          )}
        </VStack>

        <Divider />

        <VStack gap={3}>
          <Heading level={4}>Sample brand &amp; workspace reset</Heading>
          <Text color="secondary">
            Load a sample clothing brand with realistic orders, GST bills, and reminders — or reset
            your local workspace to start fresh.
          </Text>
          <HStack gap={2} wrap="wrap">
            <Button
              label="Try sample clothing brand"
              variant="secondary"
              isLoading={isBusy}
              onClick={() => void seedSampleBrand()}
            />
            <Button
              label="Reset workspace"
              variant="destructive"
              isLoading={isBusy}
              onClick={() => void resetWorkspace()}
            />
          </HStack>
        </VStack>

        <Divider />

        <QuitLemonSection />

        <AlertDialog
          isOpen={pendingRestoreFile !== null}
          onOpenChange={(open) => {
            if (!open && !isRestoreBusy) {
              setPendingRestoreFile(null);
            }
          }}
          title="Restore this workspace backup?"
          description="This replaces your current local books with the backup file. All companies, bills, and history in the backup will be restored."
          actionLabel="Restore workspace"
          cancelLabel="Keep current books"
          actionVariant="destructive"
          isActionLoading={isRestoreBusy}
          onAction={() => void confirmRestoreBackup()}
        />
      </VStack>
    );
  }

  const showMobileList = isNarrow && !mobileShowContent;

  return (
    <Layout
      height="fill"
      padding={0}
      start={
        !isNarrow ? (
          <LayoutPanel width={260} hasDivider padding={4}>
            <VStack gap={4}>
              <Heading level={2}>Setup</Heading>
              <List density="spacious" edge="flush">
                {NAV_SECTIONS.map((sec) => (
                  <ListItem
                    key={sec.id}
                    label={sec.label}
                    isSelected={activeSection === sec.id}
                    startContent={<Icon icon={sec.icon} size="sm" />}
                    onClick={() => onChangeSection(sec.id)}
                  />
                ))}
              </List>
            </VStack>
          </LayoutPanel>
        ) : undefined
      }
      content={
        <LayoutContent role="main" padding={5} isScrollable>
          {showMobileList ? (
            <VStack gap={4}>
              <Heading level={1}>Setup</Heading>
              <List density="spacious" hasDividers edge="flush">
                {NAV_SECTIONS.map((sec) => (
                  <ListItem
                    key={sec.id}
                    label={sec.label}
                    startContent={<Icon icon={sec.icon} size="sm" />}
                    onClick={() => {
                      onChangeSection(sec.id);
                      setMobileShowContent(true);
                    }}
                  />
                ))}
              </List>
            </VStack>
          ) : (
            <VStack gap={4}>
              {isNarrow && (
                <HStack>
                  <Button
                    label="All setup sections"
                    variant="ghost"
                    size="sm"
                    icon={<Icon icon={ArrowLeftIcon} size="sm" />}
                    onClick={() => setMobileShowContent(false)}
                  />
                </HStack>
              )}
              {renderPanelContent()}
            </VStack>
          )}
        </LayoutContent>
      }
    />
  );
}
