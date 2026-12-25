import {Suspense, lazy, useEffect, useRef, useState} from 'react';
import {AlertDialog} from '@astryxdesign/core/AlertDialog';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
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
  ArrowUpTrayIcon,
  BuildingOffice2Icon,
  BriefcaseIcon,
  LinkIcon,
  SparklesIcon,
  SwatchIcon,
} from '@heroicons/react/24/outline';
import {AutopilotSection} from '../features/setup/AutopilotSection';
import {DueDatesSection} from '../features/setup/DueDatesSection';
import {ReadingRecordSection} from '../features/setup/ReadingRecordSection';
import {CADetailsDisclosure} from '../components/CADetailsDisclosure';
import {RouteLoader} from '../components/RouteLoader';
import {forgetRememberedBusiness} from '../features/helpers/shared';
import {QuitLemonSection} from '../features/setup/QuitLemonSection';
import {
  apiGet,
  apiPost,
  downloadCompleteCAAuditPack,
  downloadWorkspaceBackup,
  eraseEverything,
  getErasePreview,
  getResetPreview,
  leaveSample,
  listAutoBackups,
  removeSampleEntries,
  resetWorkspace,
  restoreAutoBackup,
  restoreWorkspaceBackup,
} from '../lib/api';
import {downloadCaFile, TALLY_IMPORT_HINT, type CaFileFormat} from '../lib/caFiles';
import {
  ENTITY_TYPE_OPTIONS,
  INDIAN_STATES,
  TURNOVER_PRESETS,
  formatMoment,
  getCurrentReturnPeriod,
  getLastFinancialYear,
  isCorporateEntity,
} from '../lib/constants';
import {SETUP_ANCHOR_KEY} from '../lib/types';
import type {
  AutoBackupRecord,
  BrandProfile,
  CAAuditPackDownloadResult,
  EntityType,
  ErasePreviewResponse,
  HelperId,
  ResetPreviewResponse,
  SetupSection,
  WorkspaceBackupDownloadResult,
  WorkspaceCompaniesResponse,
  WorkspaceRestoreResponse,
  WorkspaceStateResponse,
} from '../lib/types';

const LiveStoreSyncSection = lazy(() =>
  import('../features/setup/LiveStoreSyncSection').then((m) => ({
    default: m.LiveStoreSyncSection,
  })),
);
const VendorMemorySection = lazy(() =>
  import('../features/setup/VendorMemorySection').then((m) => ({
    default: m.VendorMemorySection,
  })),
);
const GmailConnectSection = lazy(() =>
  import('../features/setup/GmailConnectSection').then((m) => ({
    default: m.GmailConnectSection,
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
const WebsitesSection = lazy(() =>
  import('../features/setup/WebsitesSection').then((m) => ({
    default: m.WebsitesSection,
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
  /** Little room, because Ask Lemon is open beside the page. */
  isCompact?: boolean;
  onChangeSection: (section: SetupSection) => void;
  onChangeColorMode: (mode: 'light' | 'dark') => void;
  onOpenCompanySwitcher: () => void;
  onOpenHelper: (helper: HelperId) => void;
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
  {id: 'uploads', label: 'Upload Files', icon: ArrowUpTrayIcon},
  {id: 'ai', label: 'AI Assistant', icon: SparklesIcon},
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
  isCompact = false,
  onChangeSection,
  onChangeColorMode,
  onOpenCompanySwitcher,
  onOpenHelper,
  onMutated,
  onWorkspaceReplaced,
}: SetupPageProps) {
  const showToast = useToast();
  const isSmallScreen = useMediaQuery('(max-width: 767px)');
  const isNarrow = isSmallScreen || isCompact;
  // A phone starts at the list of sections, unless another page asked for one of them.
  const [mobileShowContent, setMobileShowContent] = useState(
    () => activeSection !== 'business' || window.innerWidth >= 768,
  );
  const [anchorId] = useState(() => window.sessionStorage.getItem(SETUP_ANCHOR_KEY));
  const auditPeriod = activeReturnPeriod || getCurrentReturnPeriod();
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
  const [auditPackResult, setAuditPackResult] = useState<CAAuditPackDownloadResult | null>(
    null,
  );

  const [isBusy, setIsBusy] = useState(false);
  const [isBackupBusy, setIsBackupBusy] = useState(false);
  const [backupResult, setBackupResult] = useState<WorkspaceBackupDownloadResult | null>(null);
  const [backupPassword, setBackupPassword] = useState('');
  const [restoreChecksum, setRestoreChecksum] = useState('');
  const [restorePassword, setRestorePassword] = useState('');
  const [restoreNeedsPassword, setRestoreNeedsPassword] = useState(false);
  const [pendingRestoreFile, setPendingRestoreFile] = useState<File | null>(null);
  const [isRestoreBusy, setIsRestoreBusy] = useState(false);
  const [restoreResult, setRestoreResult] = useState<WorkspaceRestoreResponse | null>(null);
  const [restoreError, setRestoreError] = useState('');
  const [autoBackups, setAutoBackups] = useState<AutoBackupRecord[]>([]);
  const [isAutoBackupsLoading, setIsAutoBackupsLoading] = useState(false);
  const [pendingAutoRestore, setPendingAutoRestore] = useState<AutoBackupRecord | null>(null);
  const [isAutoRestoreBusy, setIsAutoRestoreBusy] = useState(false);
  const [resetPreview, setResetPreview] = useState<ResetPreviewResponse | null>(null);
  const [isResetBusy, setIsResetBusy] = useState(false);
  const [erasePreview, setErasePreview] = useState<ErasePreviewResponse | null>(null);
  const [isEraseBusy, setIsEraseBusy] = useState(false);
  const [isLeavingSample, setIsLeavingSample] = useState(false);
  const [isRemovingSampleEntries, setIsRemovingSampleEntries] = useState(false);
  const [confirmRemoveSampleEntries, setConfirmRemoveSampleEntries] = useState(false);
  const [actionNotice, setActionNotice] = useState('');
  const [desktopRemindersEnabled, setDesktopRemindersEnabled] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem('lemon_desktop_deadline_notifications') === '1';
    } catch {
      return false;
    }
  });

  async function handleToggleDesktopReminders(checked: boolean) {
    if (!checked) {
      setDesktopRemindersEnabled(false);
      try {
        window.localStorage.setItem('lemon_desktop_deadline_notifications', '0');
      } catch {
        // Ignore storage errors
      }
      showToast({
        body: 'Desktop filing reminders turned off. In-app reminders stay on.',
        type: 'info',
        uniqueID: 'desktop-nudge-off',
      });
      return;
    }
    if (typeof Notification !== 'undefined' && Notification.permission === 'default') {
      const perm = await Notification.requestPermission();
      if (perm !== 'granted') {
        setDesktopRemindersEnabled(false);
        showToast({
          body: 'Browser notification permission was blocked. In-app deadline banners will still show 5 days before each due date.',
          type: 'info',
          uniqueID: 'desktop-nudge-denied',
        });
        return;
      }
    } else if (typeof Notification !== 'undefined' && Notification.permission === 'denied') {
      setDesktopRemindersEnabled(false);
      showToast({
        body: 'Allow notifications for Lemon in your browser settings to enable desktop alerts.',
        type: 'error',
        uniqueID: 'desktop-nudge-blocked',
      });
      return;
    }
    setDesktopRemindersEnabled(true);
    try {
      window.localStorage.setItem('lemon_desktop_deadline_notifications', '1');
    } catch {
      // Ignore storage errors
    }
    showToast({
      body: 'Local desktop reminders enabled for 5 days before the 7th, 11th, 14th, and 20th.',
      type: 'info',
      uniqueID: 'desktop-nudge-on',
    });
  }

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
    setAuditPackResult(null);
  }, [workspace.seeded, workspace.active_company_id, activeReturnPeriod]);

  useEffect(() => {
    void refreshAutoBackups();
  }, [workspace.active_company_id]);

  // A To-Do card can ask for one section. It loads lazily, so wait until it is there.
  useEffect(() => {
    if (!anchorId) {
      return undefined;
    }
    window.sessionStorage.removeItem(SETUP_ANCHOR_KEY);
    onChangeSection('uploads');
    setMobileShowContent(true);
    let tries = 0;
    const timer = window.setInterval(() => {
      const target = document.getElementById(anchorId);
      tries += 1;
      if (target || tries >= 30) {
        window.clearInterval(timer);
        target?.scrollIntoView({block: 'start'});
      }
    }, 100);
    return () => window.clearInterval(timer);
  }, [anchorId]);

  async function refreshAutoBackups() {
    setIsAutoBackupsLoading(true);
    const res = await listAutoBackups();
    setIsAutoBackupsLoading(false);
    if (res.ok && res.data.backups) {
      setAutoBackups(res.data.backups);
    }
  }

  function formatBackupBytes(bytes: number): string {
    if (bytes < 1024) {
      return `${bytes} B`;
    }
    if (bytes < 1024 * 1024) {
      return `${Math.max(1, Math.round(bytes / 1024))} KB`;
    }
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  }

  function erasePreviewText(preview: ErasePreviewResponse): string {
    const count = (n: number, one: string, many: string) => (n > 0 ? [`${n} ${n === 1 ? one : many}`] : []);
    const items = [
      ...count(preview.bills, 'bill', 'bills'),
      ...count(preview.sales_months, 'month of sales', 'months of sales'),
      ...count(preview.bank_statements, 'bank statement', 'bank statements'),
      ...count(preview.marketplace_uploads, 'marketplace upload', 'marketplace uploads'),
      ...count(preview.tds_entries, 'TDS entry', 'TDS entries'),
      ...count(preview.chat_messages, 'chat message', 'chat messages'),
    ];
    const names = preview.company_names.join(', ');
    return [
      names
        ? `This removes ${names}, with the GST number and history.`
        : 'This removes the business details and history.',
      items.length > 0 ? `It also removes ${items.join(', ')}.` : '',
      preview.logins.length > 0
        ? `Saved logins for ${preview.logins.join(', ')} are deleted.`
        : '',
      'Your Gemini, Datalab, and Composio Gmail sign-in stay connected.',
      'A safety copy of the books is saved on this computer first. You can bring it back under Automatic backups.',
    ]
      .filter(Boolean)
      .join(' ');
  }

  function resetPreviewSummary(preview: ResetPreviewResponse): string {
    const parts = [
      `${preview.bills} ${preview.bills === 1 ? 'bill' : 'bills'}`,
      `${preview.bill_files} ${preview.bill_files === 1 ? 'bill file' : 'bill files'}`,
      `${preview.sales_months} ${preview.sales_months === 1 ? 'month' : 'months'} of sales`,
      `${preview.chat_messages} chat ${preview.chat_messages === 1 ? 'message' : 'messages'}`,
    ];
    if ((preview.tds_entries ?? 0) > 0) {
      parts.push(
        `${preview.tds_entries} TDS ${preview.tds_entries === 1 ? 'entry' : 'entries'}`,
      );
    }
    return parts.join(', ');
  }

  async function validateGstinInline(raw: string) {
    const clean = raw.trim().toUpperCase();
    setGstin(clean);
    if (!clean || clean.length < 15) {
      setGstinCheck(null);
      return;
    }
    const res = await apiGet<{valid?: boolean; state_name?: string; state_code?: string; error?: string}>(
      `/api/v1/gst/validate-gstin/${encodeURIComponent(clean)}`,
    );
    setGstinCheck(
      res.data.valid
        ? {
            type: 'success',
            message: `GSTIN format looks right (${res.data.state_name || res.data.state_code || 'state checked'}).`,
          }
        : {type: 'error', message: res.data.error || 'Invalid GSTIN checksum.'},
    );
  }

  async function saveBusinessProfile() {
    if (!brandName.trim()) {
      showToast({body: 'Please enter a brand name.', type: 'error', uniqueID: 'prof-name-err'});
      return;
    }
    setIsBusy(true);
    const res = await apiPost<WorkspaceStateResponse & {error?: string}>(
      '/api/v1/workspace/profile',
      {
        brand_name: brandName.trim(),
        brand_state: brandState,
        brand_gstin: gstin.trim().toUpperCase(),
        entity_type: entityType,
        prior_fy_turnover_inr: turnover,
      },
    );
    setIsBusy(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not update business details.',
        type: 'error',
        uniqueID: 'prof-save-err',
      });
      return;
    }
    setActionNotice(res.data.notice || '');
    showToast({body: 'Business details saved.', type: 'info', uniqueID: 'prof-save-ok'});
    await onMutated();
  }

  async function downloadCAPack(format: CaFileFormat) {
    setIsBusy(true);
    const result = await downloadCaFile(format, activeReturnPeriod);
    setIsBusy(false);
    showToast({...result, uniqueID: 'setup-ca-file'});
  }

  async function downloadCompleteAuditPack() {
    setIsBusy(true);
    const res = await downloadCompleteCAAuditPack(auditPeriod, profile.brand_id || undefined);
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
      fy_label: getLastFinancialYear(),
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
    const res = await apiPost<WorkspaceStateResponse & {error?: string}>(
      '/api/v1/workspace/seed-sample',
      {},
    );
    setIsBusy(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not load the sample clothing brand right now.',
        type: 'error',
        uniqueID: 'setup-seed-err',
      });
      return;
    }
    showToast({
      body: 'Sample clothing brand loaded in its own company — your own books are untouched.',
      type: 'info',
      uniqueID: 'setup-seed',
    });
    await onWorkspaceReplaced();
    await refreshAutoBackups();
  }

  async function handleLeaveSample() {
    setIsLeavingSample(true);
    const res = await leaveSample();
    setIsLeavingSample(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not switch back to your own business right now.',
        type: 'error',
        uniqueID: 'setup-leave-sample-err',
      });
      return;
    }
    showToast({
      body: 'Back to your own business. Your books are exactly where you left them.',
      type: 'info',
      uniqueID: 'setup-leave-sample',
    });
    await onWorkspaceReplaced();
  }

  async function beginResetWorkspace() {
    setIsBusy(true);
    const res = await getResetPreview();
    setIsBusy(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not check what would be cleared right now.',
        type: 'error',
        uniqueID: 'setup-reset-preview-err',
      });
      return;
    }
    setResetPreview(res.data);
  }

  async function confirmResetWorkspace() {
    setIsResetBusy(true);
    const res = await resetWorkspace({confirm: true});
    setIsResetBusy(false);
    setResetPreview(null);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not reset the workspace. Nothing was changed.',
        type: 'error',
        uniqueID: 'setup-reset-err',
      });
      return;
    }
    showToast({
      body: 'Cleared this company’s saved books. An automatic backup was saved first.',
      type: 'info',
      uniqueID: 'setup-reset',
    });
    await onWorkspaceReplaced();
    await refreshAutoBackups();
  }

  async function beginErase() {
    setIsBusy(true);
    const res = await getErasePreview();
    setIsBusy(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not check what would be erased right now.',
        type: 'error',
        uniqueID: 'setup-erase-preview-err',
      });
      return;
    }
    setErasePreview(res.data);
  }

  async function confirmErase() {
    setIsEraseBusy(true);
    const res = await eraseEverything({confirm: true});
    if (!res.ok) {
      setIsEraseBusy(false);
      setErasePreview(null);
      showToast({
        body: res.error || 'Could not erase. Nothing was changed.',
        type: 'error',
        uniqueID: 'setup-erase-err',
      });
      return;
    }
    forgetRememberedBusiness();
    if (res.data.still_connected.length > 0) {
      setIsEraseBusy(false);
      setErasePreview(null);
      showToast({
        body: `Erased, but ${res.data.still_connected.join(', ')} is still connected. Disconnect it in Setup before you sync.`,
        type: 'error',
        isAutoHide: false,
        uniqueID: 'setup-erase-connected',
      });
      await onWorkspaceReplaced();
      return;
    }
    // Start the app afresh, so nothing of the old business stays on screen.
    window.location.assign('/');
  }

  async function handleRemoveSampleEntries() {
    setIsRemovingSampleEntries(true);
    const res = await removeSampleEntries({confirm: true});
    setIsRemovingSampleEntries(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not remove the old sample entries right now.',
        type: 'error',
        uniqueID: 'setup-remove-sample-err',
      });
      return;
    }
    showToast({
      body: 'Removed only the old sample entries. Your own books are untouched.',
      type: 'info',
      uniqueID: 'setup-remove-sample',
    });
    await onWorkspaceReplaced();
    await refreshAutoBackups();
  }

  async function confirmAutoRestore() {
    if (!pendingAutoRestore) {
      return;
    }
    const backupName = pendingAutoRestore.name;
    setIsAutoRestoreBusy(true);
    const res = await restoreAutoBackup(backupName, {confirm: true});
    setIsAutoRestoreBusy(false);
    setPendingAutoRestore(null);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not restore that automatic backup. Nothing was changed.',
        type: 'error',
        uniqueID: 'auto-restore-err',
      });
      return;
    }
    showToast({
      body: `Restored automatic backup ${backupName}. Your previous books were backed up first.`,
      type: 'info',
      uniqueID: 'auto-restore-ok',
    });
    await onWorkspaceReplaced();
    await refreshAutoBackups();
  }

  async function handleDownloadBackup() {
    setIsBackupBusy(true);
    setBackupResult(null);
    const res = await downloadWorkspaceBackup(backupPassword);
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
    setBackupPassword('');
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
    const res = await restoreWorkspaceBackup(
      pendingRestoreFile,
      restoreChecksum,
      restorePassword,
    );
    setIsRestoreBusy(false);
    if (!res.ok || res.data.status !== 'restored') {
      const needsPassword = Boolean(res.data.needs_password);
      const message =
        res.error ||
        res.data.error ||
        (needsPassword
          ? 'This backup is password-protected. Enter its password and try again.'
          : 'Could not restore that backup. Check the backup file and try again.');
      setRestoreError(message);
      setRestoreNeedsPassword(needsPassword);
      if (!needsPassword) {
        setPendingRestoreFile(null);
        setRestorePassword('');
      }
      showToast({body: message, type: 'error', uniqueID: 'restore-err'});
      return;
    }
    setRestoreResult(res.data);
    setPendingRestoreFile(null);
    setRestoreChecksum('');
    setRestorePassword('');
    setRestoreNeedsPassword(false);
    showToast({
      body: 'Workspace restored cleanly from backup.',
      type: 'info',
      uniqueID: 'restore-ok',
    });
    await onWorkspaceReplaced();
    await refreshAutoBackups();
  }

  function renderPanelContent() {
    if (activeSection === 'business') {
      return (
        <VStack gap={5} width="100%">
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
              hasSearch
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

          <AutopilotSection profile={profile} onSaved={onMutated} />
          <ReadingRecordSection profile={profile} />

          <Divider />

          <VStack gap={2}>
            <Heading level={4}>Companies & State GSTINs</Heading>
            <Text color="secondary">
              {companyCount} registered {companyCount === 1 ? 'company' : 'companies'} ·{' '}
              {activeCompanyGstins.length} state GSTIN
              {activeCompanyGstins.length === 1 ? '' : 's'} for{' '}
              {profile.brand_name.replace(/\.+$/, '')}.
            </Text>
            <HStack>
              <Button
                label="Switch or manage companies & GSTINs"
                variant="secondary"
                onClick={onOpenCompanySwitcher}
              />
            </HStack>
          </VStack>

          <Divider />

          <Suspense fallback={<RouteLoader label="Loading your suppliers…" />}>
            <VendorMemorySection profile={profile} />
          </Suspense>
        </VStack>
      );
    }

    if (activeSection === 'connections') {
      return (
        <Suspense fallback={<RouteLoader label="Loading connections…" />}>
          <VStack gap={4} width="100%">
            <VStack gap={1}>
              <Heading level={2}>Connected Accounts</Heading>
              <Text color="secondary">
                Connect your store and your email once. Lemon then brings in orders, payouts and
                supplier bills for you.
              </Text>
            </VStack>

            <LiveStoreSyncSection
              profile={profile}
              activeReturnPeriod={activeReturnPeriod}
              onSynced={onMutated}
            />
            <GmailConnectSection profile={profile} isSampleMode={workspace.seeded} onSynced={onMutated} />

            <Card variant="muted" padding={4}>
              <VStack gap={3}>
                <VStack gap={1}>
                  <Heading level={4}>GST on your Shopify products</Heading>
                  <Text type="supporting" color="secondary">
                    Find products in your store with a wrong or missing GST rate.
                  </Text>
                </VStack>
                <HStack>
                  <Button
                    label="Check my products"
                    variant="secondary"
                    onClick={() => onOpenHelper('shopify_check')}
                  />
                </HStack>
              </VStack>
            </Card>
          </VStack>
        </Suspense>
      );
    }

    if (activeSection === 'uploads') {
      return (
        <Suspense fallback={<RouteLoader label="Loading uploads…" />}>
          <VStack gap={4} width="100%">
            <VStack gap={1}>
              <Heading level={2}>Upload Files</Heading>
              <Text color="secondary">
                Drop any file on any page and Lemon sorts it. Use this page only to add one kind of
                file by hand.
              </Text>
            </VStack>

            <BankingConnectSection profile={profile} isSampleMode={workspace.seeded} onUpdated={onMutated} />
            <MarketplacesConnectSection profile={profile} onUpdated={onMutated} />
          </VStack>
        </Suspense>
      );
    }

    if (activeSection === 'ai') {
      return (
        <Suspense fallback={<RouteLoader label="Loading AI settings…" />}>
          <VStack gap={4} width="100%">
            <VStack gap={1}>
              <Heading level={2}>AI Assistant</Heading>
              <Text color="secondary">
                Decide if Lemon may use AI, how much it may cost, and which websites it may use.
              </Text>
            </VStack>

            <AISection />
            <WebsitesSection />
          </VStack>
        </Suspense>
      );
    }

    if (activeSection === 'ca') {
      return (
        <VStack gap={5} width="100%">
          <VStack gap={1}>
            <Heading level={2}>My CA / CS</Heading>
            <Text color="secondary">
              One file with everything your CA needs for a month, and a pack for the yearly papers.
            </Text>
          </VStack>

          <VStack gap={3}>
            <Heading level={4}>Everything for one month</Heading>
            <Text color="secondary">
              Both GST returns, the supplier credit check, sales, payouts and bills, TDS statements,
              the Tally file and your original bills. You get the month you have
              chosen in Lemon.
            </Text>
            <HStack>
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
                  }`}
                />
                <CADetailsDisclosure
                  details={`Filename: ${auditPackResult.filename} | Files: ${auditPackResult.filesCount} | Filing ready: ${auditPackResult.filingReady ? 'Yes' : 'No'} | SHA-256: ${auditPackResult.sha256}`}
                />
              </VStack>
            )}
          </VStack>

          <Collapsible
            defaultIsOpen={false}
            trigger={<Text weight="medium">Download single files instead</Text>}>
            <VStack gap={2} paddingBlockStart={2}>
              <HStack gap={2} wrap="wrap">
                <Button
                  label="Tally Prime XML"
                  variant="secondary"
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
                  label="Supplier credit check (CSV)"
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
              <Text type="supporting" color="secondary">
                {TALLY_IMPORT_HINT}
              </Text>
            </VStack>
          </Collapsible>

          <Divider />

          <DueDatesSection profile={profile} isSampleMode={workspace.seeded} />

          <Divider />

          <Collapsible
            defaultIsOpen={false}
            trigger={<Text weight="medium">Yearly papers for your CA or Company Secretary</Text>}>
            <VStack gap={3} paddingBlockStart={2}>
              <Heading level={4}>ROC Deadline Tracker & CA Audit Data Room</Heading>
              <Text color="secondary">
                Lemon tracks the yearly company deadlines (MCA/ROC) and packs your books into one ZIP
                with a check code. Lemon does not file forms directly on the MCA portal — share the ZIP with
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
          </Collapsible>
        </VStack>
      );
    }

    return (
      <VStack gap={5} width="100%">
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

        <Switch
          label="Local desktop filing reminders"
          description="Show a gentle local notification 5 days before the 7th (TDS), 11th (GSTR-1), 14th (GSTR-2B), and 20th (GSTR-3B) while Lemon is open."
          value={desktopRemindersEnabled}
          onChange={(checked) => void handleToggleDesktopReminders(checked)}
        />

        <Divider />

        <VStack gap={3}>
          <Heading level={4}>Backup & Restore Workspace</Heading>
          <Text color="secondary">
            {'Save a verified offline backup copy of all companies, bills, sales, and audit history — add a password to encrypt it — or restore from an earlier backup.'}
          </Text>
          <TextInput
            label="Backup password"
            description="Locks the downloaded file. You need the same password to restore it."
            type="password"
            isOptional
            placeholder="Leave blank for a normal backup, or set a password"
            value={backupPassword}
            onChange={setBackupPassword}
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
          <Collapsible
            defaultIsOpen={false}
            trigger={
              <Text type="supporting" color="secondary" weight="medium">
                More restore options
              </Text>
            }>
            <VStack paddingBlockStart={2}>
              <TextInput
                label="Check code of the backup file"
                description="Shown under the details after a download. Lemon uses it to make sure the file was not changed."
                isOptional
                placeholder="Paste the code (SHA-256)"
                value={restoreChecksum}
                onChange={setRestoreChecksum}
              />
            </VStack>
          </Collapsible>
          <input
            ref={restoreInputRef}
            type="file"
            accept=".zip,.lemonbak"
            hidden
            onChange={(e) => {
              const file = e.target.files?.[0];
              if (file) {
                setRestoreError('');
                setRestoreResult(null);
                setRestorePassword('');
                setRestoreNeedsPassword(false);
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
                description={
                  backupResult.encrypted
                    ? 'Password-protected backup saved to your computer. Keep the password safe — Lemon never stores it.'
                    : 'Verified offline backup copy saved to your computer.'
                }
              />
              <CADetailsDisclosure
                details={`Filename: ${backupResult.filename} | SHA-256: ${backupResult.zipSha256} | DB SHA-256: ${backupResult.dbSha256} | Schema version: ${backupResult.schemaVersion}${backupResult.encrypted ? ' | Encrypted: yes' : ''}`}
              />
            </VStack>
          )}
          {restoreNeedsPassword && (
            <VStack gap={2}>
              <TextInput
                label="Password for this protected backup"
                type="password"
                placeholder="Enter the password for this encrypted backup"
                value={restorePassword}
                onChange={setRestorePassword}
              />
              {pendingRestoreFile && (
                <HStack>
                  <Button
                    label="Restore with password"
                    variant="primary"
                    size="sm"
                    isLoading={isRestoreBusy}
                    onClick={() => void confirmRestoreBackup()}
                  />
                </HStack>
              )}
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
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <Heading level={4}>Automatic backups</Heading>
            <Button
              label="Refresh list"
              variant="ghost"
              size="sm"
              isLoading={isAutoBackupsLoading}
              onClick={() => void refreshAutoBackups()}
            />
          </HStack>
          <Text color="secondary">
            Lemon saves an automatic backup before an erase, reset, restore or sample refresh.
            Newest backups are kept so you can roll back safely.
          </Text>
          {autoBackups.length === 0 ? (
            <Text color="secondary">
              {isAutoBackupsLoading
                ? 'Checking automatic backups…'
                : 'No automatic backups yet.'}
            </Text>
          ) : (
            <List density="compact" hasDividers edge="flush">
              {autoBackups.map((backup) => (
                <ListItem
                  key={backup.name}
                  label={backup.reason}
                  description={`${formatMoment(backup.created_at)} · ${formatBackupBytes(
                    backup.size_bytes,
                  )}`}
                  endContent={
                    <Button
                      label="Restore"
                      variant="secondary"
                      size="sm"
                      onClick={() => setPendingAutoRestore(backup)}
                    />
                  }
                />
              ))}
            </List>
          )}
          <CADetailsDisclosure details={`Backup file names: ${autoBackups.map((b) => b.name).join(', ') || 'none'}`} />
        </VStack>

        <Divider />

        <VStack gap={3}>
          <Heading level={4}>Sample brand &amp; workspace reset</Heading>
          <Text color="secondary">
            The sample clothing brand lives in its own separate company, so trying it never touches
            your own bills or sales. Reset workspace saves an automatic backup first, then
            clears this company’s books and keeps its name, GSTIN and audit history.
          </Text>
          <HStack gap={2} wrap="wrap">
            {workspace.is_sample_company ? (
              <Button
                label="Back to my business"
                variant="secondary"
                isLoading={isLeavingSample}
                onClick={() => void handleLeaveSample()}
              />
            ) : (
              <Button
                label="Try sample clothing brand"
                variant="secondary"
                isLoading={isBusy}
                onClick={() => void seedSampleBrand()}
              />
            )}
            <Button
              label="Reset workspace"
              variant="destructive"
              isLoading={isBusy}
              onClick={() => void beginResetWorkspace()}
            />
            {(workspace.sample_entries_count ?? 0) > 0 && (
              <Button
                label="Remove the sample entries"
                variant="secondary"
                isLoading={isRemovingSampleEntries}
                onClick={() => setConfirmRemoveSampleEntries(true)}
              />
            )}
          </HStack>
          {(workspace.sample_entries_count ?? 0) > 0 && (
            <Text color="secondary">
              {workspace.sample_entries_count} old sample{' '}
              {workspace.sample_entries_count === 1 ? 'entry is' : 'entries are'} mixed into your
              real business books. Removing them keeps your own rows untouched.
            </Text>
          )}
        </VStack>

        <Divider />

        <VStack gap={3}>
          <Heading level={4}>Start again with a new company</Heading>
          <Text color="secondary">
            Erases every company, its books and its saved store logins, then opens the welcome
            steps so you can enter a new registration. A safety copy of the books is saved first.
          </Text>
          <HStack gap={2} wrap="wrap">
            <Button
              label="Erase everything & start fresh"
              variant="destructive"
              isLoading={isBusy}
              onClick={() => void beginErase()}
            />
          </HStack>
        </VStack>

        <Divider />

        <QuitLemonSection />

        <AlertDialog
          isOpen={pendingRestoreFile !== null && !restoreNeedsPassword}
          onOpenChange={(open) => {
            if (!open && !isRestoreBusy) {
              setPendingRestoreFile(null);
              setRestorePassword('');
              setRestoreNeedsPassword(false);
            }
          }}
          title="Restore this workspace backup?"
          description="This replaces your current local books with the backup file. An automatic backup of your current books is saved first. If the backup is password-protected, Lemon will ask for its password."
          actionLabel="Restore workspace"
          cancelLabel="Keep current books"
          actionVariant="destructive"
          isActionLoading={isRestoreBusy}
          onAction={() => void confirmRestoreBackup()}
        />

        <AlertDialog
          isOpen={pendingAutoRestore !== null}
          onOpenChange={(open) => {
            if (!open && !isAutoRestoreBusy) {
              setPendingAutoRestore(null);
            }
          }}
          title="Restore this automatic backup?"
          description={
            pendingAutoRestore
              ? `This replaces your current local books with the automatic backup from ${formatMoment(pendingAutoRestore.created_at)} (${pendingAutoRestore.reason}). An automatic backup of your current books is saved first.`
              : ''
          }
          actionLabel="Restore automatic backup"
          cancelLabel="Keep current books"
          actionVariant="destructive"
          isActionLoading={isAutoRestoreBusy}
          onAction={() => void confirmAutoRestore()}
        />

        <AlertDialog
          isOpen={resetPreview !== null}
          onOpenChange={(open) => {
            if (!open && !isResetBusy) {
              setResetPreview(null);
            }
          }}
          title={`Reset saved books for ${resetPreview?.company_name || 'this company'}?`}
          description={
            resetPreview
              ? `This clears ${resetPreviewSummary(resetPreview)} from ${
                  resetPreview.company_name || 'this company'
                }. Your company name, GSTIN and audit history stay. An automatic backup is saved first.`
              : ''
          }
          actionLabel="Reset & save backup"
          cancelLabel="Keep my books"
          actionVariant="destructive"
          isActionLoading={isResetBusy}
          onAction={() => void confirmResetWorkspace()}
        />

        <AlertDialog
          isOpen={erasePreview !== null}
          onOpenChange={(open) => {
            if (!open && !isEraseBusy) {
              setErasePreview(null);
            }
          }}
          title="Erase everything and start fresh?"
          description={erasePreview ? erasePreviewText(erasePreview) : ''}
          actionLabel="Erase & start fresh"
          cancelLabel="Keep my books"
          actionVariant="destructive"
          isActionLoading={isEraseBusy}
          onAction={() => void confirmErase()}
        />

        <AlertDialog
          isOpen={confirmRemoveSampleEntries}
          onOpenChange={(open) => {
            if (!open && !isRemovingSampleEntries) {
              setConfirmRemoveSampleEntries(false);
            }
          }}
          title="Remove the old sample entries?"
          description={`This removes ${workspace.sample_entries_count ?? 0} sample ${
            (workspace.sample_entries_count ?? 0) === 1 ? 'entry' : 'entries'
          } from this company only. An automatic backup is saved first, and your own bills, sales and audit history stay intact.`}
          actionLabel="Remove sample entries"
          cancelLabel="Keep everything"
          actionVariant="destructive"
          isActionLoading={isRemovingSampleEntries}
          onAction={() => {
            setConfirmRemoveSampleEntries(false);
            void handleRemoveSampleEntries();
          }}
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
              <List density="spacious" edge="outset">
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
          <VStack width="100%" hAlign="center">
            <VStack gap={4} width="100%" maxWidth={720}>
              {showMobileList ? (
                <VStack gap={4} width="100%">
                  <Heading level={1}>Setup</Heading>
                  <List density="spacious" hasDividers edge="outset">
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
                <VStack gap={4} width="100%">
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
                  {(workspace.notice || actionNotice) && (
                    <Banner
                      status="info"
                      collapsible={false}
                      title="Good to know"
                      description={workspace.notice || actionNotice}
                    />
                  )}
                  {renderPanelContent()}
                </VStack>
              )}
            </VStack>
          </VStack>
        </LayoutContent>
      }
    />
  );
}
