import {useState} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Dialog, DialogHeader} from '@astryxdesign/core/Dialog';
import {Divider} from '@astryxdesign/core/Divider';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Icon} from '@astryxdesign/core/Icon';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {BuildingOffice2Icon} from '@heroicons/react/24/outline';
import {
  activateCompanyGstin,
  activateWorkspaceCompany,
  addCompanyGstin,
  apiGet,
  createWorkspaceCompany,
} from '../lib/api';
import {ENTITY_TYPE_OPTIONS, INDIAN_STATES, TURNOVER_PRESETS} from '../lib/constants';
import type {
  BrandProfile,
  CompanyGSTINRecord,
  EntityType,
  WorkspaceCompaniesResponse,
} from '../lib/types';

interface CompanySwitcherDialogProps {
  isOpen: boolean;
  companiesData: WorkspaceCompaniesResponse | null;
  activeProfile: BrandProfile;
  onClose: () => void;
  onCompanyOrGstinChanged: (message: string) => Promise<void>;
  onOpenBusinessSetup: () => void;
}

interface InlineCheck {
  type: 'success' | 'error';
  message: string;
}

interface FeedbackState {
  status: 'success' | 'error' | 'info';
  message: string;
}

export function CompanySwitcherDialog({
  isOpen,
  companiesData,
  activeProfile,
  onClose,
  onCompanyOrGstinChanged,
  onOpenBusinessSetup,
}: CompanySwitcherDialogProps) {
  const showToast = useToast();
  const [isBusy, setIsBusy] = useState(false);
  const [feedback, setFeedback] = useState<FeedbackState | null>(null);

  const [showAddGstin, setShowAddGstin] = useState(false);
  const [newGstin, setNewGstin] = useState('');
  const [newGstinLabel, setNewGstinLabel] = useState('');
  const [newGstinCheck, setNewGstinCheck] = useState<InlineCheck | null>(null);

  const [showAddCompany, setShowAddCompany] = useState(false);
  const [newCompanyName, setNewCompanyName] = useState('');
  const [newCompanyState, setNewCompanyState] = useState('MH');
  const [newCompanyGstin, setNewCompanyGstin] = useState('');
  const [newCompanyGstinCheck, setNewCompanyGstinCheck] = useState<InlineCheck | null>(null);
  const [newCompanyEntityType, setNewCompanyEntityType] = useState<EntityType>('private_limited');
  const [newCompanyTurnover, setNewCompanyTurnover] = useState('1200000.00');

  const companies = companiesData?.companies ?? [];
  const activeCompanyId = companiesData?.active_company_id || activeProfile.brand_id || 'default';
  const activeCompany = companies.find((company) => company.company_id === activeCompanyId);
  const activeCompanyName = activeCompany?.brand_name || activeProfile.brand_name;
  const activeCompanyIsSample = Boolean(activeCompany?.is_sample);
  const gstins = (companiesData?.gstins_by_company?.[activeCompanyId] ?? []).filter(
    (rec) => rec.gstin.trim().length > 0,
  );

  async function verifyGstin(
    raw: string,
    onClean: (clean: string) => void,
    onStatus: (status: InlineCheck | null) => void,
    onValidStateCode?: (stateCode: string) => void,
  ) {
    const clean = raw.trim().toUpperCase();
    onClean(clean);
    if (!clean || clean.length < 15) {
      onStatus(null);
      return;
    }
    const res = await apiGet<{
      valid?: boolean;
      state_code?: string;
      state_name?: string;
      error?: string;
    }>(`/api/v1/gst/validate-gstin/${encodeURIComponent(clean)}`);
    if (res.data.valid && res.data.state_code && onValidStateCode) {
      onValidStateCode(res.data.state_code);
    }
    onStatus(
      res.data.valid
        ? {
            type: 'success',
            message: `GSTIN format looks right (${res.data.state_name || res.data.state_code || 'state checked'}).`,
          }
        : {type: 'error', message: res.data.error || 'Invalid GSTIN checksum.'},
    );
  }

  function reportError(message: string, toastId: string) {
    setFeedback({status: 'error', message});
    showToast({body: message, type: 'error', uniqueID: toastId});
  }

  async function handleSwitchCompany(companyId: string) {
    if (companyId === activeCompanyId || isBusy) {
      return;
    }
    setIsBusy(true);
    setFeedback(null);
    const res = await activateWorkspaceCompany(companyId);
    setIsBusy(false);
    if (!res.ok) {
      reportError(
        res.error || res.data.error || 'Could not switch to that company right now.',
        'company-switch-err',
      );
      return;
    }
    const switchedName =
      res.data.company?.brand_name ||
      companies.find((company) => company.company_id === companyId)?.brand_name ||
      'your company';
    setShowAddGstin(false);
    setShowAddCompany(false);
    await onCompanyOrGstinChanged(`Switched to ${switchedName}.`);
  }

  async function handleActivateGstin(rec: CompanyGSTINRecord) {
    if (rec.is_primary || isBusy) {
      return;
    }
    setIsBusy(true);
    setFeedback(null);
    const res = await activateCompanyGstin(activeCompanyId, rec.gstin_id);
    setIsBusy(false);
    if (!res.ok) {
      reportError(
        res.error || res.data.error || 'Could not switch to that state GSTIN right now.',
        'gstin-switch-err',
      );
      return;
    }
    await onCompanyOrGstinChanged(`Active GSTIN changed to ${rec.gstin} (${rec.state_code}).`);
  }

  async function handleAddGstin() {
    if (activeCompanyIsSample) {
      reportError(
        'The sample company keeps its demo GSTIN. Switch to your own business to add state GSTINs.',
        'gstin-add-err',
      );
      return;
    }
    const clean = newGstin.trim().toUpperCase();
    if (clean.length !== 15) {
      reportError('Enter a 15-digit GST number for the new state branch.', 'gstin-add-err');
      return;
    }
    if (newGstinCheck?.type === 'error') {
      reportError(newGstinCheck.message, 'gstin-add-err');
      return;
    }
    setIsBusy(true);
    setFeedback(null);
    const label = newGstinLabel.trim() || `${clean.slice(0, 2)} Branch`;
    const res = await addCompanyGstin(activeCompanyId, {
      gstin: clean,
      label,
      is_primary: true,
    });
    setIsBusy(false);
    if (!res.ok) {
      reportError(
        res.error || res.data.error || 'Could not add that state GSTIN.',
        'gstin-add-err',
      );
      return;
    }
    setNewGstin('');
    setNewGstinLabel('');
    setNewGstinCheck(null);
    setShowAddGstin(false);
    await onCompanyOrGstinChanged(`Added GSTIN ${clean} and set it as primary.`);
  }

  async function handleCreateCompany() {
    const cleanName = newCompanyName.trim();
    if (!cleanName) {
      reportError('Enter a brand or company name to add another company.', 'company-add-err');
      return;
    }
    if (newCompanyGstin.trim() && newCompanyGstinCheck?.type === 'error') {
      reportError(newCompanyGstinCheck.message, 'company-add-err');
      return;
    }
    const cleanGstin = newCompanyGstin.trim().toUpperCase();
    setIsBusy(true);
    setFeedback(null);
    const createRes = await createWorkspaceCompany({
      brand_name: cleanName,
      state_code: newCompanyState,
      gstin: cleanGstin || undefined,
      entity_type: newCompanyEntityType,
      prior_fy_turnover_inr: newCompanyTurnover,
    });
    if (!createRes.ok || !createRes.data.company) {
      setIsBusy(false);
      reportError(
        createRes.error || createRes.data.error || 'Could not create that company.',
        'company-add-err',
      );
      return;
    }
    const created = createRes.data.company;
    const activateRes = await activateWorkspaceCompany(created.company_id);
    setIsBusy(false);
    if (!activateRes.ok) {
      reportError(
        activateRes.error ||
          activateRes.data.error ||
          'Created the company, but could not switch to it right now.',
        'company-add-err',
      );
      return;
    }
    setNewCompanyName('');
    setNewCompanyGstin('');
    setNewCompanyGstinCheck(null);
    setNewCompanyState('MH');
    setNewCompanyEntityType('private_limited');
    setNewCompanyTurnover('1200000.00');
    setShowAddCompany(false);
    setShowAddGstin(false);
    await onCompanyOrGstinChanged(`Switched to ${created.brand_name}.`);
  }

  function handleOpenBusinessSetup() {
    onClose();
    onOpenBusinessSetup();
  }

  return (
    <Dialog
      isOpen={isOpen}
      onOpenChange={(open) => !open && onClose()}
      width={560}
      padding={5}>
      <VStack gap={4}>
        <DialogHeader
          title="Companies & State GSTINs"
          onOpenChange={(open) => !open && onClose()}
        />

        <HStack gap={2} vAlign="center" wrap="wrap">
          <StatusDot
            variant={activeProfile.brand_gstin ? 'success' : 'neutral'}
            label={activeProfile.brand_state}
          />
          <Text color="secondary">
            Active business:{' '}
            <Text weight="semibold">{activeCompanyName}</Text>
          </Text>
        </HStack>

        {feedback && (
          <Banner
            status={feedback.status}
            collapsible={false}
            title={feedback.status === 'error' ? 'Could not finish that change' : 'Workspace updated'}
            description={feedback.message}
          />
        )}

        <VStack gap={2}>
          <Heading level={4}>Switch company</Heading>
          {companies.length === 0 ? (
            <Text color="secondary">No companies saved yet. Add your first company below.</Text>
          ) : (
            <List density="compact" hasDividers edge="flush">
              {companies.map((company) => {
                const isActive = company.company_id === activeCompanyId;
                return (
                  <ListItem
                    key={company.company_id}
                    label={company.brand_name || company.company_id}
                    description={`${company.state_code} · ${company.gstin || 'No GSTIN yet'}${
                      company.is_sample ? ' · Sample company' : ''
                    }`}
                    isSelected={isActive}
                    onClick={() => {
                      if (!isActive) {
                        void handleSwitchCompany(company.company_id);
                      }
                    }}
                    endContent={
                      <HStack gap={1.5} vAlign="center">
                        {isActive && <Badge label="Active" variant="success" />}
                        {company.is_sample && <Badge label="Sample" variant="neutral" />}
                      </HStack>
                    }
                  />
                );
              })}
            </List>
          )}
        </VStack>

        <Divider />

        <VStack gap={2}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <Heading level={4}>State GSTINs for {activeCompanyName}</Heading>
            <Button
              label="Add state GSTIN"
              variant="secondary"
              size="sm"
              isDisabled={activeCompanyIsSample}
              onClick={() => setShowAddGstin((prev) => !prev)}
            />
          </HStack>
          <Text type="supporting" color="secondary">
            {activeCompanyIsSample
              ? 'The sample company keeps its demo GSTIN. Switch to your own business to add state GSTINs.'
              : 'Switch the active state GSTIN in one click — Lemon updates your filing state and GSTIN automatically.'}
          </Text>
          {gstins.length === 0 ? (
            <Text color="secondary">No GSTINs registered for this company yet.</Text>
          ) : (
            <List density="compact" hasDividers edge="flush">
              {gstins.map((rec) => (
                <ListItem
                  key={rec.gstin_id}
                  label={rec.label || rec.gstin}
                  description={`${rec.state_code} · ${rec.gstin}`}
                  isSelected={rec.is_primary}
                  onClick={() => {
                    if (!rec.is_primary) {
                      void handleActivateGstin(rec);
                    }
                  }}
                  endContent={
                    rec.is_primary ? (
                      <Badge label="Primary" variant="success" />
                    ) : (
                      <Text type="supporting" color="secondary">
                        Use
                      </Text>
                    )
                  }
                />
              ))}
            </List>
          )}

          {showAddGstin && !activeCompanyIsSample && (
            <VStack gap={3}>
              <FormLayout>
                <TextInput
                  label="GSTIN (15 digits)"
                  placeholder="e.g. 06AABCG1234R1ZI"
                  value={newGstin}
                  onChange={(value) => void verifyGstin(value, setNewGstin, setNewGstinCheck)}
                  status={newGstinCheck ?? undefined}
                />
                <TextInput
                  label="Branch label"
                  placeholder="e.g. Haryana Warehouse"
                  value={newGstinLabel}
                  onChange={setNewGstinLabel}
                />
              </FormLayout>
              <HStack>
                <Button
                  label="Add & use this GSTIN"
                  variant="primary"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void handleAddGstin()}
                />
              </HStack>
            </VStack>
          )}
        </VStack>

        <Divider />

        <VStack gap={2}>
          <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
            <Heading level={4}>Add another company</Heading>
            <Button
              label="Add another company"
              variant="secondary"
              size="sm"
              onClick={() => setShowAddCompany((prev) => !prev)}
            />
          </HStack>
          {showAddCompany && (
            <VStack gap={3}>
              <FormLayout>
                <TextInput
                  label="Brand or company name"
                  placeholder="e.g. Haryana Threads LLP"
                  value={newCompanyName}
                  onChange={setNewCompanyName}
                />
                <Selector
                  label="Home state"
                  options={INDIAN_STATES}
                  value={newCompanyState}
                  onChange={(value) => value && setNewCompanyState(value)}
                />
                <TextInput
                  label="GST number (GSTIN)"
                  isOptional
                  placeholder="Leave blank if not GST registered yet"
                  value={newCompanyGstin}
                  onChange={(value) =>
                    void verifyGstin(
                      value,
                      setNewCompanyGstin,
                      setNewCompanyGstinCheck,
                      (code) => {
                        if (INDIAN_STATES.some((s) => s.value === code)) {
                          setNewCompanyState(code);
                        }
                      },
                    )
                  }
                  status={newCompanyGstinCheck ?? undefined}
                />
                <Selector
                  label="Business structure"
                  options={ENTITY_TYPE_OPTIONS.map((option) => ({
                    value: option.value,
                    label: option.label,
                    description: option.description,
                  }))}
                  value={newCompanyEntityType}
                  onChange={(value) => value && setNewCompanyEntityType(value as EntityType)}
                />
                <Selector
                  label="Approximate yearly sales"
                  options={TURNOVER_PRESETS}
                  value={newCompanyTurnover}
                  onChange={(value) => value && setNewCompanyTurnover(value)}
                />
              </FormLayout>
              <HStack>
                <Button
                  label="Create & switch to this company"
                  variant="primary"
                  size="sm"
                  isLoading={isBusy}
                  onClick={() => void handleCreateCompany()}
                />
              </HStack>
            </VStack>
          )}
        </VStack>

        <Divider />

        <HStack hAlign="start">
          <Button
            label="Edit active business details"
            variant="ghost"
            size="sm"
            icon={<Icon icon={BuildingOffice2Icon} size="sm" />}
            onClick={handleOpenBusinessSetup}
          />
        </HStack>
      </VStack>
    </Dialog>
  );
}
