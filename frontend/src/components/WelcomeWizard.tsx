import {useRef, useState} from 'react';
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
import {ACCEPTED_UPLOAD_EXTENSIONS} from '../lib/folderIntake';
import type {BrandProfile, EntityType} from '../lib/types';

interface WelcomeWizardProps {
  initialProfile: BrandProfile;
  /** The files the founder chose; the app reads them once the business details are saved. */
  onFinished: (files: File[]) => void;
  onSeededSample: () => void;
}

const STEPS = [
  {label: 'Your brand', isOptional: false},
  {label: 'GST & size', isOptional: true},
  {label: 'First files', isOptional: true},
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
  const [chosenFiles, setChosenFiles] = useState<File[]>([]);
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [isSeeding, setIsSeeding] = useState(false);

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

  async function saveProfileAndFinish(files: File[]) {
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
    onFinished(files);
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
    void saveProfileAndFinish(chosenFiles);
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
        <LayoutContent>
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
                  hasSearch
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
                <Heading level={3}>Bring in your first bills and files (optional)</Heading>
                <Text color="secondary">
                  Add supplier bills, your sales file or a bank file now, or skip this and add them
                  later.
                </Text>
              </VStack>

              <HStack gap={3} wrap="wrap">
                <Button
                  label="Add bills and files"
                  variant="secondary"
                  onClick={() => fileRef.current?.click()}
                />
                <input
                  ref={fileRef}
                  type="file"
                  multiple
                  accept={ACCEPTED_UPLOAD_EXTENSIONS}
                  hidden
                  onChange={(e) => {
                    const list = e.target.files ? Array.from(e.target.files) : [];
                    e.target.value = '';
                    setChosenFiles((prev) => [...prev, ...list]);
                  }}
                />
              </HStack>

              {chosenFiles.length > 0 && (
                <Text>
                  {chosenFiles.length === 1
                    ? `${chosenFiles[0].name} is ready.`
                    : `${chosenFiles.length} files are ready.`}{' '}
                  Lemon reads {chosenFiles.length === 1 ? 'it' : 'them'} when you press Finish.
                </Text>
              )}

              <Divider />
              <Text type="supporting" color="secondary">
                You can connect Gmail, Shopify, or change any of these details later in Setup.
              </Text>
            </VStack>
          )}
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
                      void saveProfileAndFinish([]);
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
                label={step === STEPS.length - 1 ? 'Finish & open Lemon' : 'Next'}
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
