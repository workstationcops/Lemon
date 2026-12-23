import {useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Step, Stepper} from '@astryxdesign/core/Stepper';
import {Switch} from '@astryxdesign/core/Switch';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiPost} from '../../lib/api';
import {formatInr, isCorporateEntity, plainText} from '../../lib/constants';
import {LAUNCH_CATEGORIES, PRODUCT_MAKING_OPTIONS} from '../../lib/launchOptions';
import type {BrandProfile} from '../../lib/types';
import {AnswerCard} from './HelperResult';

interface UdyamResult {
  msme_tier?: string;
  trader_only_trap?: boolean;
  recommended_primary_nic?: {nic_5digit: string; title: string; activity_type: string} | null;
  tm_fee_with_udyam_inr?: string;
  tm_fee_without_udyam_inr?: string;
  tm_fee_savings_inr?: string;
  warnings?: string[];
}

interface ChecklistResult {
  gst_registration_mandatory?: boolean;
  mandatory_reasons?: string[];
  filing_auth_mode?: string;
  checklist?: Array<{doc_code: string; status: string}>;
  warnings?: string[];
}

interface TrademarkResult {
  suggested_classes?: Array<{class_number: number; title: string; role: string}>;
  govt_fee_per_class_inr?: string;
  total_govt_fee_inr?: string;
  potential_udyam_savings_inr?: string;
  section_9_generic_risk?: boolean;
  conflicts?: Array<{existing_mark: string; nice_class: number; match_reason: string}>;
  warnings?: string[];
}

const PREMISES_OPTIONS = [
  {value: 'rented', label: 'Rented office or home'},
  {value: 'owned', label: 'My own property'},
  {value: 'consent_family', label: "Family member's home"},
  {value: 'coworking_virtual', label: 'Coworking or virtual office'},
];

const PREMISES_PAPER: Record<string, string> = {
  rented: 'Rent agreement',
  owned: 'Your own property papers',
  consent_family: 'Consent letter from the owner',
  coworking_virtual: 'Seat agreement with the coworking space',
};

// The reasons come back with section numbers; a founder reads why in plain words.
const REASONS: Array<[string, string]> = [
  ['Section 24(i) ', 'you ship orders to other states'],
  ['Section 24(ix)', 'you sell on marketplaces such as Amazon or Flipkart'],
  ['Section 24(iii)', 'you pay for foreign software and owe the GST on it yourself'],
  ['Section 22 ', 'your yearly sales are above the limit for your state'],
];

const NO_PAPERS = {
  pan: false,
  phone: false,
  constitution: false,
  premises: false,
  utility: false,
  nameMatch: false,
  headLease: false,
  bank: false,
  dsc: false,
};

type Paper = keyof typeof NO_PAPERS;

function joinWords(words: string[]): string {
  return words.length > 1
    ? `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`
    : words.join('');
}

export function LaunchHelper({profile}: {profile: BrandProfile}) {
  const [step, setStep] = useState(0);
  const [category, setCategory] = useState('');
  const [activity, setActivity] = useState('');
  const [udyam, setUdyam] = useState<UdyamResult | null>(null);

  const [premises, setPremises] = useState('');
  const [shipsInterstate, setShipsInterstate] = useState(false);
  const [onMarketplace, setOnMarketplace] = useState(false);
  const [foreignSoftware, setForeignSoftware] = useState(false);
  const [papers, setPapers] = useState(NO_PAPERS);
  const [checklist, setChecklist] = useState<ChecklistResult | null>(null);

  const [brandName, setBrandName] = useState(profile.brand_name || '');
  const [sells, setSells] = useState('');
  const [hasCertificate, setHasCertificate] = useState(false);
  const [trademark, setTrademark] = useState<TrademarkResult | null>(null);

  const [error, setError] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const requestRef = useRef(0);

  const isProprietor = profile.entity_type === 'proprietorship';
  const needsSignature = isCorporateEntity(profile.entity_type);

  // A result belongs to the answers on screen; changing one removes it.
  function clearResults() {
    requestRef.current += 1;
    setError('');
    setIsBusy(false);
  }

  useEffect(() => {
    requestRef.current += 1;
    setUdyam(null);
    setChecklist(null);
    setTrademark(null);
    setIsBusy(false);
    setError('');
  }, [profile.entity_type, profile.brand_state, profile.prior_fy_turnover_inr]);

  async function ask<T>(path: string, body: unknown, isAnswer: (data: T) => boolean) {
    requestRef.current += 1;
    const request = requestRef.current;
    setIsBusy(true);
    setError('');
    const res = await apiPost<T>(path, body);
    if (request !== requestRef.current) {
      return null;
    }
    setIsBusy(false);
    if (!isAnswer(res.data)) {
      setError('Lemon could not check this. Look at your answers and the details in Setup.');
      return null;
    }
    return res.data;
  }

  async function checkUdyam() {
    if (!category || !activity) {
      return;
    }
    const data = await ask<UdyamResult>(
      '/api/v1/launch/udyam-advisor',
      {
        entity_type: profile.entity_type,
        category_key: category,
        activity_model: activity,
        plant_machinery_investment_inr: '0.00',
        annual_turnover_inr: profile.prior_fy_turnover_inr || '0.00',
        plans_trademark_filing: true,
        planned_tm_classes: 1,
      },
      (answer) => Boolean(answer.recommended_primary_nic),
    );
    setUdyam(data);
  }

  async function checkPapers() {
    if (!premises) {
      return;
    }
    // Every answer is sent: the server's own defaults would count an unticked paper as held.
    const data = await ask<ChecklistResult>(
      '/api/v1/launch/reg01-preflight',
      {
        entity_type: profile.entity_type,
        brand_state: profile.brand_state,
        premises_type: premises,
        pan_number: '',
        expected_annual_turnover_inr: profile.prior_fy_turnover_inr || '0.00',
        ships_interstate: shipsInterstate,
        sells_on_marketplace: onMarketplace,
        uses_foreign_saas_usd: foreignSoftware,
        aadhaar_mobile_linked: papers.phone,
        has_pan_and_aadhaar: papers.pan,
        has_entity_constitution_doc: !isProprietor && papers.constitution,
        has_premises_agreement_or_noc: papers.premises,
        has_owner_utility_or_tax_bill: papers.utility,
        owner_name_matches_utility_bill: papers.nameMatch,
        // The tick itself says the bill is recent.
        utility_bill_age_days: 0,
        has_head_lease_or_operator_noc: premises === 'coworking_virtual' && papers.headLease,
        has_bank_proof_ready: papers.bank,
        has_director_class3_dsc: needsSignature && papers.dsc,
      },
      (answer) => Boolean(answer.checklist?.length),
    );
    setChecklist(data);
  }

  async function checkName() {
    if (!brandName.trim() || !sells) {
      return;
    }
    const data = await ask<TrademarkResult>(
      '/api/v1/launch/trademark-check',
      {
        brand_name: brandName.trim(),
        category_keys: [sells],
        include_class_35_retail: true,
        entity_type: profile.entity_type,
        has_udyam_or_dpiit: hasCertificate,
      },
      (answer) => Boolean(answer.suggested_classes?.length),
    );
    setTrademark(data);
  }

  function editPapers<T>(setter: (value: T) => void) {
    return (value: T) => {
      clearResults();
      setChecklist(null);
      setter(value);
    };
  }

  const paperBox = (key: Paper, label: string) => (
    <CheckboxInput
      key={key}
      label={label}
      value={papers[key]}
      onChange={(checked) =>
        editPapers(setPapers)({...papers, [key]: Boolean(checked)})
      }
    />
  );

  const premisesPaper = PREMISES_PAPER[premises] || '';
  const paperName: Record<string, string> = {
    KYC_PAN_AADHAAR: 'PAN and Aadhaar of all owners',
    AADHAAR_OTP_AUTH: 'A phone number linked to Aadhaar',
    ENTITY_CONSTITUTION: 'Company or partnership papers',
    PREMISES_CONTRACT: premisesPaper,
    UTILITY_BILL: papers.utility
      ? "The owner's name the same on both papers"
      : "The owner's electricity bill or property tax receipt, not older than 2 months",
    HEAD_LEASE_CHAIN: "The coworking company's permission to let the space",
    RULE_26_1_DSC: 'A digital signature',
    BANK_PROOF_RULE10A: 'Bank statement or cancelled cheque',
  };
  const notReady = (checklist?.checklist || []).filter((item) => item.status !== 'ready');
  const missing = notReady.filter((item) => item.doc_code !== 'BANK_PROOF_RULE10A');
  const bankMissing = notReady.length > missing.length;
  const reasons = (checklist?.mandatory_reasons || []).map(
    (reason) => REASONS.find(([start]) => reason.startsWith(start))?.[1] || plainText(reason),
  );
  const nic = udyam?.recommended_primary_nic;
  const tooLarge = udyam?.msme_tier === 'large_not_msme';

  return (
    <VStack gap={4}>
      <Stepper
        activeStep={step}
        onStepClick={(next) => {
          clearResults();
          setStep(next);
        }}>
        <Step step={0} label="Udyam" />
        <Step step={1} label="GST papers" />
        <Step step={2} label="Brand name" />
      </Stepper>

      {step === 0 && (
        <VStack gap={3}>
          <Text color="secondary">
            Udyam is the free government registration for small businesses.
          </Text>
          <FormLayout>
            <Selector
              label="What do you sell?"
              placeholder="Choose what you sell"
              options={LAUNCH_CATEGORIES}
              value={category || undefined}
              onChange={(value) => {
                clearResults();
                setUdyam(null);
                setCategory(value);
              }}
            />
            <Selector
              label="How are products made?"
              placeholder="Choose how they are made"
              options={PRODUCT_MAKING_OPTIONS}
              value={activity || undefined}
              onChange={(value) => {
                clearResults();
                setUdyam(null);
                setActivity(value);
              }}
            />
          </FormLayout>
          {(!category || !activity) && (
            <Text color="secondary">Choose both to see your business code.</Text>
          )}
          <HStack gap={2} wrap="wrap">
            <Button
              label="Find my business code"
              variant="primary"
              isDisabled={!category || !activity}
              isLoading={isBusy}
              onClick={() => void checkUdyam()}
            />
            <Button label="Next: GST papers" variant="secondary" onClick={() => setStep(1)} />
          </HStack>
          {udyam && nic && (
            <AnswerCard>
              {tooLarge ? (
                <Text weight="medium">
                  Your business is above the size limit for Udyam registration.
                </Text>
              ) : (
                <>
                  <Text weight="medium">
                    Your business code (NIC) is {nic.nic_5digit}: {nic.title}.
                  </Text>
                  <Text>Registration is free. Register at udyamregistration.gov.in.</Text>
                  {!isProprietor && Number(udyam.tm_fee_savings_inr) > 0 && (
                    <Text>
                      With the certificate a trademark costs{' '}
                      {formatInr(udyam.tm_fee_with_udyam_inr)} per class instead of{' '}
                      {formatInr(udyam.tm_fee_without_udyam_inr)}.
                    </Text>
                  )}
                  {udyam.trader_only_trap && (
                    <Text>
                      As a reseller you do not get the Udyam protection against buyers who pay
                      late.
                    </Text>
                  )}
                </>
              )}
              <CADetailsDisclosure
                details={[
                  `NIC activity type: ${nic.activity_type}.`,
                  ...(udyam.warnings || []).map((warning) => plainText(warning)),
                ].join(' ')}
              />
            </AnswerCard>
          )}
        </VStack>
      )}

      {step === 1 && (
        <VStack gap={3}>
          <Selector
            label="Where is your business address?"
            placeholder="Choose the type of place"
            options={PREMISES_OPTIONS}
            value={premises || undefined}
            onChange={(value) => {
              clearResults();
              setChecklist(null);
              setPremises(value);
              // Another type of place needs other papers.
              setPapers((current) => ({
                ...current,
                premises: false,
                utility: false,
                nameMatch: false,
                headLease: false,
              }));
            }}
          />
          <Switch
            label="Do you ship orders outside your home state?"
            value={shipsInterstate}
            onChange={editPapers(setShipsInterstate)}
          />
          <Switch
            label="Do you sell on Amazon, Flipkart or another marketplace?"
            value={onMarketplace}
            onChange={editPapers(setOnMarketplace)}
          />
          <Switch
            label="Do you pay for foreign software in dollars?"
            value={foreignSoftware}
            onChange={editPapers(setForeignSoftware)}
          />
          {premises ? (
            <VStack gap={2}>
              <Text weight="semibold">Tick what you have ready</Text>
              {paperBox('pan', 'PAN and Aadhaar of all owners')}
              {paperBox('phone', 'A phone number linked to Aadhaar')}
              {!isProprietor && paperBox('constitution', 'Company or partnership papers')}
              {paperBox('premises', premisesPaper)}
              {paperBox(
                'utility',
                "The owner's electricity bill or property tax receipt, not older than 2 months",
              )}
              {paperBox('nameMatch', "The owner's name is the same on both")}
              {premises === 'coworking_virtual' &&
                paperBox('headLease', "The coworking company's permission to let the space")}
              {paperBox('bank', 'Bank statement or cancelled cheque')}
              {needsSignature && paperBox('dsc', 'A digital signature')}
            </VStack>
          ) : (
            <Text color="secondary">Choose the type of place to see the papers you need.</Text>
          )}
          <HStack gap={2} wrap="wrap">
            <Button
              label="Check my papers"
              variant="primary"
              isDisabled={!premises}
              isLoading={isBusy}
              onClick={() => void checkPapers()}
            />
            <Button label="Next: Brand name" variant="secondary" onClick={() => setStep(2)} />
          </HStack>
          {checklist && (
            <AnswerCard>
              {missing.length === 0 ? (
                <Text weight="semibold">You have everything for the application.</Text>
              ) : (
                <>
                  <Text weight="semibold">Still missing:</Text>
                  {missing.map((item) => (
                    <Text key={item.doc_code}>• {paperName[item.doc_code] || item.doc_code}</Text>
                  ))}
                </>
              )}
              {bankMissing && (
                <Text>
                  Bank statement or cancelled cheque: you can apply without it. Add your bank
                  account within 30 days of getting the GST number, and before your first return.
                </Text>
              )}
              <Text>
                {checklist.gst_registration_mandatory
                  ? `You need GST registration, because ${joinWords(reasons)}.`
                  : 'From what you told Lemon, you do not need GST registration yet, as long as your yearly sales stay under the limit for your state.'}
              </Text>
              <CADetailsDisclosure
                details={[
                  ...(checklist.mandatory_reasons || []),
                  checklist.filing_auth_mode || '',
                  ...(checklist.warnings || []),
                ]
                  .filter(Boolean)
                  .map((line) => plainText(line))
                  .join(' ')}
              />
            </AnswerCard>
          )}
        </VStack>
      )}

      {step === 2 && (
        <VStack gap={3}>
          <FormLayout>
            <TextInput
              label="Brand name to check"
              value={brandName}
              onChange={(value) => {
                clearResults();
                setTrademark(null);
                setBrandName(value);
              }}
              onEnter={() => void checkName()}
            />
            <Selector
              label="What do you sell under this name?"
              placeholder="Choose what you sell"
              options={LAUNCH_CATEGORIES}
              value={sells || undefined}
              onChange={(value) => {
                clearResults();
                setTrademark(null);
                setSells(value);
              }}
            />
          </FormLayout>
          <Switch
            label="I have a Udyam or startup certificate"
            value={hasCertificate}
            onChange={(value) => {
              clearResults();
              setTrademark(null);
              setHasCertificate(value);
            }}
          />
          {(!brandName.trim() || !sells) && (
            <Text color="secondary">Type the name and choose what you sell.</Text>
          )}
          <Button
            label="Check the name and fee"
            variant="primary"
            isDisabled={!brandName.trim() || !sells}
            isLoading={isBusy}
            onClick={() => void checkName()}
          />
          {trademark && (
            <AnswerCard>
              <Text weight="semibold">File in these classes</Text>
              {(trademark.suggested_classes || []).map((cls) => (
                <Text key={cls.class_number}>
                  Class {cls.class_number}: {cls.title}
                  {cls.role.startsWith('Recommended') ? ' (recommended, for selling online)' : ''}
                </Text>
              ))}
              <Text weight="medium">
                Government fee: {formatInr(trademark.govt_fee_per_class_inr)} per class,{' '}
                {formatInr(trademark.total_govt_fee_inr)} in total.
              </Text>
              {Number(trademark.potential_udyam_savings_inr) > 0 && (
                <Text>
                  With a Udyam or startup certificate you would pay{' '}
                  {formatInr(trademark.potential_udyam_savings_inr)} less.
                </Text>
              )}
              {(trademark.conflicts || []).map((hit) => (
                <Text key={`${hit.existing_mark}-${hit.nice_class}`}>
                  Look-alike warning: your name is close to "{hit.existing_mark}" in class{' '}
                  {hit.nice_class}.
                </Text>
              ))}
              {trademark.section_9_generic_risk && (
                <Text>
                  This name may be refused because it is very short or only describes the
                  product. Add a word of your own.
                </Text>
              )}
              {!trademark.conflicts?.length && (
                <Text>
                  No clash with the well-known names Lemon knows. Search the official website
                  before you file.
                </Text>
              )}
              <CADetailsDisclosure
                details={[
                  ...(trademark.conflicts || []).map((hit) => plainText(hit.match_reason)),
                  ...(trademark.warnings || []).map((warning) => plainText(warning)),
                  'Official search: tmrsearch.ipindia.gov.in',
                ].join(' ')}
              />
            </AnswerCard>
          )}
        </VStack>
      )}

      {error && <Text role="alert">{error}</Text>}
    </VStack>
  );
}
