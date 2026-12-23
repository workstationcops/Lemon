import {useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiPost, lookupFxRate} from '../../lib/api';
import {formatDay, formatInr, getTodayIsoDate, plainText} from '../../lib/constants';
import type {BrandProfile} from '../../lib/types';
import {AnswerCard} from './HelperResult';
import {cleanNumber, isAboveZero, numberStatus, pctText, rupeesExact} from './shared';

interface RcmResult {
  rcm_igst_18?: string;
  inr_value?: string;
}

interface TdsResult {
  tds_applicable?: boolean;
  tds_rate?: string;
  tds_amount?: string;
  total_tds_payable?: string;
  tds_deposit_due_date?: string | null;
  form_26q_due_date?: string | null;
  applicable_form?: string;
  plain_english_summary?: string;
}

interface AdsSoftwareHelperProps {
  profile: BrandProfile;
  isSampleMode: boolean;
}

const RATE_FROM_STATEMENT = 'Type the rate from your card statement';

export function AdsSoftwareHelper({profile, isSampleMode}: AdsSoftwareHelperProps) {
  const [usd, setUsd] = useState('');
  const [rate, setRate] = useState('');
  const [rateNote, setRateNote] = useState('Looking up today’s dollar rate…');
  const [adBill, setAdBill] = useState('');
  const [paidBefore, setPaidBefore] = useState('');
  const [rcm, setRcm] = useState<RcmResult | null>(null);
  const [tds, setTds] = useState<TdsResult | null>(null);
  const [error, setError] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const requestRef = useRef(0);
  const hasTypedRate = useRef(false);

  useEffect(() => {
    let isOpen = true;
    void lookupFxRate('USD', getTodayIsoDate()).then((res) => {
      if (!isOpen) {
        return;
      }
      const quote = res.data;
      if (res.ok && quote.is_live_reference && quote.rate && !hasTypedRate.current) {
        setRate(quote.rate);
        setRateNote(
          `Looked up for ${formatDay(quote.effective_date)}. Your card may charge a slightly different rate.`,
        );
      } else {
        setRateNote(RATE_FROM_STATEMENT);
      }
    });
    return () => {
      isOpen = false;
    };
  }, []);

  function edit(setter: (value: string) => void) {
    return (value: string) => {
      requestRef.current += 1;
      setRcm(null);
      setTds(null);
      setError('');
      setIsBusy(false);
      setter(value);
    };
  }

  const cleanUsd = cleanNumber(usd);
  const cleanRate = cleanNumber(rate, 4);
  const cleanAdBill = cleanNumber(adBill);
  const cleanPaidBefore = cleanNumber(paidBefore);
  const hasSoftware = isAboveZero(cleanUsd) && isAboveZero(cleanRate);
  const hasAds = isAboveZero(cleanAdBill) && (!paidBefore.trim() || cleanPaidBefore !== null);
  const missing =
    isAboveZero(cleanUsd) && !isAboveZero(cleanRate)
      ? 'Still needed: the dollar rate.'
      : hasSoftware || hasAds
        ? ''
        : 'Type a software bill, a Meta ad bill, or both.';
  // Claiming GST back needs a GST number; the sample brand is treated as registered.
  const canClaimBack = isSampleMode || Boolean(profile.brand_gstin.trim());

  async function calculate() {
    if (missing) {
      return;
    }
    requestRef.current += 1;
    const request = requestRef.current;
    setIsBusy(true);
    setError('');
    const [software, ads] = await Promise.all([
      hasSoftware
        ? apiPost<RcmResult>('/api/v1/audit/rcm-check', {usd_amount: cleanUsd, fx_rate: cleanRate})
        : null,
      hasAds
        ? apiPost<TdsResult>('/api/v1/tds/meta-check', {
            entity_type: profile.entity_type,
            prior_fy_turnover_inr: profile.prior_fy_turnover_inr || '0.00',
            vendor_kind: 'meta_india',
            invoice_taxable_inr: cleanAdBill,
            ...(cleanPaidBefore ? {fy_cumulative_spend_inr: cleanPaidBefore} : {}),
          })
        : null,
    ]);
    if (request !== requestRef.current) {
      return;
    }
    setIsBusy(false);
    const softwareOk = !software || Boolean(software.data.rcm_igst_18);
    const adsOk = !ads || typeof ads.data.tds_applicable === 'boolean';
    setRcm(software && softwareOk ? software.data : null);
    setTds(ads && adsOk ? ads.data : null);
    if (!softwareOk || !adsOk) {
      setError('Lemon could not work this out. Check the amounts you typed.');
    }
  }

  return (
    <VStack gap={3}>
      <FormLayout>
        <TextInput
          label="Foreign software bill ($)"
          isOptional
          placeholder="e.g. 39"
          value={usd}
          status={numberStatus(usd)}
          onChange={edit(setUsd)}
          onEnter={() => void calculate()}
        />
        <TextInput
          label="Dollar rate (₹ for $1)"
          isOptional
          description={rateNote}
          placeholder="Rate from your card statement"
          value={rate}
          status={numberStatus(rate, 4)}
          onChange={(value) => {
            hasTypedRate.current = true;
            edit(setRate)(value);
          }}
          onEnter={() => void calculate()}
        />
        <TextInput
          label="Meta India ad bill, before GST (₹)"
          isOptional
          placeholder="e.g. 50000"
          value={adBill}
          status={numberStatus(adBill)}
          onChange={edit(setAdBill)}
          onEnter={() => void calculate()}
        />
        <TextInput
          label="Already paid to Meta since 1 April, before this bill (₹)"
          isOptional
          value={paidBefore}
          status={numberStatus(paidBefore)}
          onChange={edit(setPaidBefore)}
          onEnter={() => void calculate()}
        />
      </FormLayout>
      {missing && <Text color="secondary">{missing}</Text>}
      <Button
        label="Work out the tax"
        variant="primary"
        isDisabled={Boolean(missing)}
        isLoading={isBusy}
        onClick={() => void calculate()}
      />
      {error && <Text role="alert">{error}</Text>}
      {rcm && (
        <AnswerCard>
          <Text weight="medium">
            {canClaimBack
              ? `You pay ${rupeesExact(rcm.rcm_igst_18)} GST on this bill yourself and claim the same amount back, so it costs you nothing extra.`
              : `GST on this bill is ${rupeesExact(rcm.rcm_igst_18)}. Claiming it back needs a GST number, and Setup has none. Ask your CA how to handle this bill.`}
          </Text>
          <CADetailsDisclosure
            details={`Bill value ${formatInr(rcm.inr_value)}. Reverse charge IGST at 18% goes in GSTR-3B Table 3.1(d) and comes back as input tax credit in row 4(A)(2).`}
          />
        </AnswerCard>
      )}
      {tds && (
        <AnswerCard>
          <Text weight="medium">
            {tds.tds_applicable
              ? `TDS on these ads: ${rupeesExact(tds.total_tds_payable || tds.tds_amount)} (${pctText(tds.tds_rate || '0')}). Pay it to the government by ${formatDay(tds.tds_deposit_due_date || '')} and report it in ${tds.applicable_form} by ${formatDay(tds.form_26q_due_date || '')}.`
              : 'No TDS on this amount.'}
          </Text>
          <CADetailsDisclosure details={plainText(tds.plain_english_summary || '')} />
        </AnswerCard>
      )}
    </VStack>
  );
}
