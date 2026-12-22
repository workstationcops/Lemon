import {useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Divider} from '@astryxdesign/core/Divider';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {
  Layout,
  LayoutContent,
  LayoutFooter,
  LayoutHeader,
} from '@astryxdesign/core/Layout';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, StackItem, VStack} from '@astryxdesign/core/Stack';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {apiGet, apiPost} from '../lib/api';
import {
  ENTITY_TYPE_OPTIONS,
  INDIAN_STATES,
  TURNOVER_PRESETS,
} from '../lib/constants';
import {routeUploadedFile} from '../lib/fileRouter';
import type {BrandProfile, EntityType} from '../lib/types';

interface WelcomeWizardProps {
  initialProfile: BrandProfile;
  onFinished: () => void;
  onSeededSample: () => void;
}

const STEPS = [
  {label: 'Your brand', isOptional: false},
  {label: 'GST & size', isOptional: true},
  {label: 'First bill', isOptional: true},
];

export function WelcomeWizard({
  initialProfile,
  onFinished,
  onSeededSample,
}: WelcomeWizardProps) {
  const showToast = useToast();
  const [step, setStep] = useState(0);
  const [brandName, setBrandName] = useState(initialProfile.brand_name || '');
  const [brandState, setBrandState] = useState(initialProfile.brand_state || 'MH');
  const [entityType, setEntityType] = useState<EntityType>(
    initialProfile.entity_type || 'private_limited',
  );
  const [noGstYet, setNoGstYet] = useState(false);
  const [gstin, setGstin] = useState('');
  const [gstinNote, setGstinNote] = useState<{
    type: 'success' | 'error';
    message: string;
  } | null>(null);
  const [turnover, setTurnover] = useState('1200000.00');
  const [nameError, setNameError] = useState('');
  const [uploadedFeedback, setUploadedFeedback] = useState<{
    status: 'success' | 'warning' | 'error';
    title: string;
    description: string;
  } | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isSeeding, setIsSeeding] = useState(false);
  const [isUploading, setIsUploading] = useState(false);

  const fileRef = useRef<HTMLInputElement | null>(null);

  async function validateGstinLive(raw: string) {
    const clean = raw.trim().toUpperCase();
    setGstin(clean);
    if (!clean || clean.length < 15) {
      setGstinNote(null);
      return;
    }
    const res = await apiGet<{valid?: boolean; state_name?: string; state_code?: string; error?: string}>(
      `/api/v1/gst/validate-gstin/${encodeURIComponent(clean)}`,
    );
    if (res.data.valid) {
      if (res.data.state_code && res.data.state_code !== brandState) {
        setBrandState(res.data.state_code);
      }
      setGstinNote({
        type: 'success',
        message: `GSTIN format looks right (${res.data.state_name || res.data.state_code || 'state checked'}).`,
      });
    } else {
      setGstinNote({
        type: 'error',
        message: res.data.error || 'That GST number looks incorrect. Please double-check it.',
      });
    }
  }

  async function saveProfileAndFinish() {
    const cleanName = brandName.trim() || 'My D2C Brand';
    setIsSubmitting(true);
    const res = await apiPost<{error?: string}>('/api/v1/workspace/profile', {
      brand_name: cleanName,
      brand_state: brandState,
      brand_gstin: noGstYet ? '' : gstin.trim().toUpperCase(),
      entity_type: entityType,
      prior_fy_turnover_inr: turnover,
    });
    setIsSubmitting(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not save your business details. Please check your GST number.',
        type: 'error',
        uniqueID: 'welcome-profile-err',
      });
      return;
    }
    showToast({
      body: `Welcome, ${cleanName}! Lemon is ready.`,
      type: 'info',
      uniqueID: 'welcome-done',
    });
    onFinished();
  }

  async function handleSampleBrand() {
    setIsSeeding(true);
    const res = await apiPost('/api/v1/workspace/seed-sample', {});
    setIsSeeding(false);
    if (!res.ok) {
      showToast({
        body: 'Could not load the sample brand right now.',
        type: 'error',
        uniqueID: 'seed-err',
      });
      return;
    }
    showToast({
      body: 'Loaded the sample clothing brand in its own company. Your own books are untouched.',
      type: 'info',
      uniqueID: 'seed-ok',
    });
    onSeededSample();
  }

  async function handleFirstFile(file?: File) {
    if (!file) {
      return;
    }
    setIsUploading(true);
    const savedProfile: BrandProfile = {
      brand_id: 'default',
      brand_name: brandName.trim() || 'My D2C Brand',
      brand_state: brandState,
      brand_gstin: noGstYet ? '' : gstin.trim().toUpperCase(),
      entity_type: entityType,
      prior_fy_turnover_inr: turnover,
    };
    const outcome = await routeUploadedFile(file, savedProfile);
    setIsUploading(false);
    if (outcome.kind === 'sales_csv_pair_needed') {
      setUploadedFeedback({
        status: 'warning',
        title: 'Pair this sales file to check it',
        description: `Attached ${outcome.filename}. Finish setup to match it in Money & Tax.`,
      });
    } else if (outcome.kind === 'unsupported') {
      setUploadedFeedback({
        status: 'error',
        title: 'Could not read file',
        description: `${outcome.title} — ${outcome.message}`,
      });
    } else {
      const safeEndState =
        outcome.kind === 'bill' && outcome.bill
          ? outcome.bill.safe_end_state
          : outcome.status === 'success'
            ? 'auto_verified'
            : outcome.status === 'warning'
              ? 'needs_review'
              : 'hard_integrity_block';
      const combinedText = `${outcome.title} ${outcome.message}`;
      const hasBillError =
        safeEndState === 'hard_integrity_block' ||
        safeEndState === 'needs_review' ||
        outcome.status === 'error' ||
        /bill math is broken|could not|failed|broken/i.test(combinedText);
      const isWarning =
        safeEndState === 'needs_review' ||
        outcome.status === 'warning' ||
        /needs attention|review|to-do/i.test(combinedText);
      const status: 'success' | 'warning' | 'error' =
        safeEndState === 'hard_integrity_block' || outcome.status === 'error'
          ? 'error'
          : hasBillError || isWarning
            ? 'warning'
            : 'success';
      const title =
        status === 'error'
          ? 'Could not read file'
          : status === 'warning'
            ? 'Bill needs attention'
            : outcome.title || 'File saved cleanly';
      setUploadedFeedback({
        status,
        title,
        description: `${outcome.title} — ${outcome.message}`,
      });
    }
  }

  function handleNext() {
    if (step === 0) {
      if (!brandName.trim()) {
        setNameError('Enter your brand or store name to continue.');
        return;
      }
      setNameError('');
      setStep(1);
      return;
    }
    if (step === 1) {
      if (!noGstYet && gstin.trim() && gstinNote?.type === 'error') {
        showToast({
          body: gstinNote.message,
          type: 'error',
          uniqueID: 'gstin-check-err',
        });
        return;
      }
      setStep(2);
      return;
    }
    void saveProfileAndFinish();
  }

  return (
    <Layout
      height="fill"
      contentWidth={640}
      padding={6}
      header={
        <LayoutHeader hasDivider paddingBlockEnd={4}>
          <VStack gap={4}>
            <HStack hAlign="between" vAlign="center" wrap="wrap" gap={3}>
              <VStack gap={1}>
                <Heading level={1}>Welcome to Lemon</Heading>
                <Text color="secondary">
                  Answer three quick questions so Lemon handles your tax rules in the background.
                </Text>
              </VStack>
              <Button
                label="Try sample clothing brand"
                variant="ghost"
                size="sm"
                isLoading={isSeeding}
                onClick={() => void handleSampleBrand()}
              />
            </HStack>
            <Stepper
              activeStep={step}
              onStepClick={(idx) => {
                if (idx <= step || brandName.trim()) {
                  setStep(idx);
                }
              }}>
              {STEPS.map((s, idx) => (
                <Step key={s.label} step={idx} label={s.label} isOptional={s.isOptional} />
              ))}
            </Stepper>
          </VStack>
        </LayoutHeader>
      }
      content={
        <LayoutContent padding={0}>
          <HStack hAlign="center" width="100%">
            <VStack maxWidth={640} width="100%">
          {step === 0 && (
            <VStack gap={5} paddingBlock={5}>
              <FormLayout>
                <TextInput
                  label="What is your brand or store name?"
                  placeholder="e.g. Kora Cotton Studio"
                  value={brandName}
                  onChange={(val) => {
                    setBrandName(val);
                    if (val.trim()) {
                      setNameError('');
                    }
                  }}
                  isRequired
                  status={nameError ? {type: 'error', message: nameError} : undefined}
                />
                <Selector
                  label="Which state are you based in?"
                  description="Used automatically to pick the right local vs interstate GST rules."
                  options={INDIAN_STATES}
                  value={brandState}
                  onChange={(val) => val && setBrandState(val)}
                />
                <Selector
                  label="How is your business set up?"
                  description="Hides company rules that do not apply to you."
                  options={ENTITY_TYPE_OPTIONS.map((o) => ({
                    value: o.value,
                    label: o.label,
                    description: o.description,
                  }))}
                  value={entityType}
                  onChange={(val) => val && setEntityType(val as EntityType)}
                />
              </FormLayout>
            </VStack>
          )}

          {step === 1 && (
            <VStack gap={5} paddingBlock={5}>
              <FormLayout>
                <CheckboxInput
                  label="I do not have a GST number yet"
                  description="That is fine — Lemon can still help you track expenses and get ready for GST."
                  value={noGstYet}
                  onChange={(checked) => {
                    setNoGstYet(checked);
                    if (checked) {
                      setGstinNote(null);
                    }
                  }}
                />
                {!noGstYet && (
                  <TextInput
                    label="Your GST number (GSTIN)"
                    isOptional
                    placeholder="e.g. 27AABCP3322K1ZI"
                    value={gstin}
                    onChange={(val) => void validateGstinLive(val)}
                    status={
                      gstinNote
                        ? {type: gstinNote.type, message: gstinNote.message}
                        : undefined
                    }
                  />
                )}
                <Selector
                  label="Approximate yearly sales"
                  description="Helps Lemon decide which tax filings and invoice rules apply."
                  options={TURNOVER_PRESETS}
                  value={turnover}
                  onChange={(val) => val && setTurnover(val)}
                />
              </FormLayout>
            </VStack>
          )}

          {step === 2 && (
            <VStack gap={5} paddingBlock={5}>
              <VStack gap={2}>
                <Heading level={3}>Bring in your first bill (optional)</Heading>
                <Text color="secondary">
                  Drop a purchase bill, PDF, or bank CSV now, or skip straight to Ask Lemon and
                  upload anytime.
                </Text>
              </VStack>

              <HStack gap={3} wrap="wrap">
                <Button
                  label="Upload a bill or bank CSV"
                  variant="secondary"
                  isLoading={isUploading}
                  onClick={() => fileRef.current?.click()}
                />
                <input
                  ref={fileRef}
                  type="file"
                  accept=".pdf,.png,.jpg,.jpeg,.webp,.txt,.csv,.json"
                  hidden
                  onChange={(e) => {
                    const file = e.target.files?.[0];
                    e.target.value = '';
                    void handleFirstFile(file);
                  }}
                />
              </HStack>

              {uploadedFeedback && (
                <Banner
                  status={uploadedFeedback.status}
                  collapsible={false}
                  title={uploadedFeedback.title}
                  description={uploadedFeedback.description}
                />
              )}

              <Divider />
              <Text type="supporting" color="secondary">
                You can connect Gmail, Shopify, or change any of these details later in Setup.
              </Text>
            </VStack>
          )}
            </VStack>
          </HStack>
        </LayoutContent>
      }
      footer={
        <LayoutFooter>
          <HStack gap={3} vAlign="center" hAlign="between" wrap="wrap">
            <StackItem>
              {STEPS[step].isOptional && (
                <Button
                  label="Skip this step"
                  variant="ghost"
                  onClick={() => {
                    if (step === 1) {
                      setStep(2);
                    } else {
                      void saveProfileAndFinish();
                    }
                  }}
                />
              )}
            </StackItem>
            <Text type="supporting" color="secondary">
              Step {step + 1} of {STEPS.length}
            </Text>
            <HStack gap={2}>
              <Button
                label="Back"
                variant="secondary"
                isDisabled={step === 0}
                onClick={() => setStep((s) => Math.max(0, s - 1))}
              />
              <Button
                label={step === STEPS.length - 1 ? 'Finish & open Ask Lemon' : 'Next'}
                variant="primary"
                isLoading={isSubmitting}
                onClick={handleNext}
              />
            </HStack>
          </HStack>
        </LayoutFooter>
      }
    />
  );
}
