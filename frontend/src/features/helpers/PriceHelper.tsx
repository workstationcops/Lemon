import {useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {List, ListItem} from '@astryxdesign/core/List';
import {MetadataList, MetadataListItem} from '@astryxdesign/core/MetadataList';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {ProductTypePicker, type ProductChoice} from '../../components/ProductTypePicker';
import {apiGet, apiPost, type ApiResult} from '../../lib/api';
import {INDIAN_STATES, formatInr, getTodayIsoDate} from '../../lib/constants';
import type {BrandProfile} from '../../lib/types';
import {AnswerCard, ShownAnswer} from './HelperResult';
import {cleanNumber, isAboveZero, missingLine, numberStatus, pctText} from './shared';

interface CheckedItem {
  category: string;
  hsn_code: string;
  paid_amount: string;
  taxable_value: string;
  gst_rate: string;
  cgst: string;
  sgst: string;
  igst: string;
  total_tax: string;
  over_tax_risk: string;
  warnings: string[];
}

interface CheckResult {
  items?: CheckedItem[];
  total_tax: string;
  applied_combo_rate: string | null;
  exceptions?: Array<{code: string}>;
}

interface ComboRow {
  id: number;
  product: ProductChoice | null;
  price: string;
}

interface RateEntry {
  code: string;
  description: string;
  rate_rule: string;
  flat_rate: string;
  low_rate: string;
  high_rate: string;
}

const MAX_COMBO_ROWS = 5;

function toItem(product: ProductChoice, price: string, discount: string) {
  return {
    sku: product.sku || '',
    description: product.description,
    hsn_code: product.hsnCode,
    quantity: '1',
    mrp_inclusive: price,
    discount_amount: discount,
  };
}

/** Why no figures can be shown; empty when the answer holds a known rate for every product. */
function checkProblem(res: ApiResult<CheckResult>): string {
  const items = res.data.items || [];
  if (items.some((item) => item.category === 'unlisted')) {
    return 'Lemon does not know this product. Save its tax code and GST rate under Product tax codes, then pick it here.';
  }
  if (items.length === 0 || res.safeEndState === 'hard_integrity_block') {
    return res.status === 0 && res.error
      ? res.error
      : 'Lemon could not work this out. Check the prices you typed.';
  }
  return '';
}

export function PriceHelper({profile}: {profile: BrandProfile}) {
  const [tab, setTab] = useState<'discount' | 'rate' | 'combo'>('discount');
  const [isBusy, setIsBusy] = useState(false);
  const [error, setError] = useState('');
  const requestRef = useRef(0);

  const [product, setProduct] = useState<ProductChoice | null>(null);
  const [price, setPrice] = useState('');
  const [discount, setDiscount] = useState('');
  const [buyerState, setBuyerState] = useState('');
  const [result, setResult] = useState<CheckResult | null>(null);

  const [query, setQuery] = useState('');
  const [entries, setEntries] = useState<RateEntry[] | null>(null);

  const [comboRows, setComboRows] = useState<ComboRow[]>([
    {id: 1, product: null, price: ''},
    {id: 2, product: null, price: ''},
  ]);
  const [boxPrice, setBoxPrice] = useState('');
  const [comboResult, setComboResult] = useState<CheckResult | null>(null);

  // A result belongs to what was typed; any change removes it.
  function clearResults() {
    requestRef.current += 1;
    setResult(null);
    setComboResult(null);
    setError('');
    setIsBusy(false);
  }

  function edit<T>(setter: (value: T) => void) {
    return (value: T) => {
      clearResults();
      setter(value);
    };
  }

  function editRow(id: number, patch: Partial<ComboRow>) {
    clearResults();
    setComboRows((rows) => rows.map((row) => (row.id === id ? {...row, ...patch} : row)));
  }

  const cleanPrice = cleanNumber(price);
  const cleanDiscount = discount.trim() ? cleanNumber(discount) : '0';
  const discountTooBig =
    cleanPrice !== null && cleanDiscount !== null && Number(cleanDiscount) >= Number(cleanPrice);
  const discountMissing = missingLine([
    [product !== null, 'the product'],
    [isAboveZero(cleanPrice), 'the normal price'],
    [cleanDiscount !== null && !discountTooBig, 'a discount smaller than the price'],
    [buyerState !== '', "the customer's state"],
  ]);

  const cleanBoxPrice = cleanNumber(boxPrice);
  const comboMissing = missingLine([
    [comboRows.every((row) => row.product !== null), 'each product'],
    [comboRows.every((row) => isAboveZero(cleanNumber(row.price))), 'each normal price'],
    [isAboveZero(cleanBoxPrice), 'the box price'],
  ]);

  async function runCheck(
    body: Record<string, unknown>,
    show: (value: CheckResult) => void,
  ) {
    clearResults();
    const request = requestRef.current;
    setIsBusy(true);
    const turnover = profile.prior_fy_turnover_inr;
    const res = await apiPost<CheckResult>('/api/v1/gst/check-multi', {
      seller_state: profile.brand_state,
      supply_date: getTodayIsoDate(),
      ...(turnover ? {aato_inr: turnover} : {}),
      ...body,
    });
    if (request !== requestRef.current) {
      return;
    }
    setIsBusy(false);
    const problem = checkProblem(res);
    if (problem) {
      setError(problem);
      return;
    }
    show(res.data);
  }

  function checkDiscount() {
    if (discountMissing || !product || !cleanPrice || cleanDiscount === null) {
      return;
    }
    void runCheck(
      {buyer_state: buyerState, items: [toItem(product, cleanPrice, cleanDiscount)]},
      setResult,
    );
  }

  function checkCombo() {
    if (comboMissing || !cleanBoxPrice) {
      return;
    }
    void runCheck(
      {
        buyer_state: profile.brand_state,
        is_combo_pack: true,
        combo_price_inclusive: cleanBoxPrice,
        items: comboRows.map((row) =>
          toItem(row.product as ProductChoice, cleanNumber(row.price) as string, '0'),
        ),
      },
      setComboResult,
    );
  }

  async function searchRates() {
    const q = query.trim();
    if (!q) {
      setEntries(null);
      return;
    }
    clearResults();
    const request = requestRef.current;
    setIsBusy(true);
    const res = await apiGet<{entries?: RateEntry[]}>(
      `/api/v1/hsn/catalog?q=${encodeURIComponent(q)}`,
    );
    if (request !== requestRef.current) {
      return;
    }
    setIsBusy(false);
    if (!res.ok) {
      setError('Lemon could not search just now. Try again.');
      return;
    }
    setEntries((res.data.entries || []).slice(0, 8));
  }

  const item = result?.items?.[0];

  function comboSentence(combo: CheckResult): {text: string; tip: string} {
    const rate = combo.applied_combo_rate || combo.items?.[0]?.gst_rate || '0';
    const head = `GST on this box is ${pctText(rate)} (${formatInr(combo.total_tax)})`;
    const codes = (combo.exceptions || []).map((ex) => ex.code);
    if (codes.includes('MIXED_SUPPLY_HIGHEST_RATE')) {
      return {
        text: `${head}, because the highest rate in the box counts for everything.`,
        tip: 'Tip: products sold with their own separate prices keep their own rates. Ask your CA before you change how you sell this box.',
      };
    }
    if (codes.includes('COMBO_THRESHOLD_18_SLAB')) {
      return {
        text: `${head}, because one price for the whole box is above the limit for the lower rate.`,
        tip: '',
      };
    }
    return {text: `${head}.`, tip: ''};
  }

  const comboHints = [...new Set((comboResult?.items || []).flatMap((i) => i.warnings))];

  return (
    <VStack gap={4}>
      <TabList
        hasDivider
        value={tab}
        onChange={(v) => {
          clearResults();
          setTab(v as 'discount' | 'rate' | 'combo');
        }}>
        <Tab value="discount" label="Price & discount" />
        <Tab value="rate" label="Find a tax rate" />
        <Tab value="combo" label="Gift / combo pack" />
      </TabList>

      {tab === 'discount' && (
        <VStack gap={3}>
          <ProductTypePicker
            label="What are you selling?"
            value={product}
            onChange={edit(setProduct)}
          />
          <FormLayout>
            <TextInput
              label="Normal price including GST (₹)"
              placeholder="e.g. 2999"
              value={price}
              status={numberStatus(price)}
              onChange={edit(setPrice)}
              onEnter={checkDiscount}
            />
            <TextInput
              label="Discount (₹)"
              isOptional
              placeholder="e.g. 450"
              value={discount}
              status={numberStatus(discount)}
              onChange={edit(setDiscount)}
              onEnter={checkDiscount}
            />
            <Selector
              label="Customer's state"
              placeholder="Choose a state"
              options={INDIAN_STATES}
              hasSearch
              value={buyerState || undefined}
              onChange={edit(setBuyerState)}
            />
          </FormLayout>
          {discountMissing && <Text color="secondary">{discountMissing}</Text>}
          <Button
            label="Check the GST"
            variant="primary"
            isDisabled={Boolean(discountMissing)}
            isLoading={isBusy}
            onClick={checkDiscount}
          />
          {item && (
            <AnswerCard>
              <MetadataList orientation="vertical">
                <MetadataListItem label="Price to pay">
                  {formatInr(item.paid_amount)}
                </MetadataListItem>
                <MetadataListItem label="GST rate">{pctText(item.gst_rate)}</MetadataListItem>
                <MetadataListItem label="GST in it">
                  {formatInr(item.total_tax)}
                </MetadataListItem>
              </MetadataList>
              {item.warnings.map((warning) => (
                <Text key={warning} weight="medium">
                  {warning}
                </Text>
              ))}
              <CADetailsDisclosure
                details={[
                  `Tax code ${item.hsn_code}.`,
                  `Price before GST ${formatInr(item.taxable_value)}.`,
                  Number(item.igst) > 0
                    ? `IGST ${formatInr(item.igst)}.`
                    : `CGST ${formatInr(item.cgst)} and SGST ${formatInr(item.sgst)}.`,
                  Number(item.over_tax_risk) > 0
                    ? 'GST collected above the legal amount must be paid to the government (CGST Section 76).'
                    : '',
                ].join(' ')}
              />
            </AnswerCard>
          )}
        </VStack>
      )}

      {tab === 'rate' && (
        <VStack gap={3}>
          <HStack gap={2} vAlign="end" wrap="wrap">
            <TextInput
              label="Type a product name (no codes needed)"
              placeholder="e.g. soap, hoodie, face serum, courier"
              value={query}
              onChange={(value) => {
                clearResults();
                setQuery(value);
                setEntries(null);
              }}
              onEnter={() => void searchRates()}
            />
            <Button
              label="Search"
              variant="primary"
              isLoading={isBusy}
              onClick={() => void searchRates()}
            />
          </HStack>
          {entries && entries.length === 0 && (
            <Text role="status">
              Lemon does not know this product. Try a simpler word, or ask your CA for the rate.
            </Text>
          )}
          {entries && entries.length > 0 && (
            <ShownAnswer>
              <VStack gap={2}>
                <List density="compact" hasDividers>
                  {entries.map((entry) => (
                    <ListItem
                      key={entry.code}
                      label={<Text>{entry.description}</Text>}
                      endContent={
                        <Text weight="medium">
                          {entry.rate_rule.startsWith('value_threshold')
                            ? `${pctText(entry.low_rate)} / ${pctText(entry.high_rate)}`
                            : pctText(entry.flat_rate)}
                        </Text>
                      }
                    />
                  ))}
                </List>
                {entries.some((entry) => entry.rate_rule.startsWith('value_threshold')) && (
                  <Text type="supporting" color="secondary">
                    Where two rates are shown, the price of each piece decides which one applies.
                  </Text>
                )}
                <CADetailsDisclosure
                  details={`Tax codes: ${entries.map((e) => `${e.code} (${e.description})`).join('; ')}`}
                />
              </VStack>
            </ShownAnswer>
          )}
        </VStack>
      )}

      {tab === 'combo' && (
        <VStack gap={3}>
          <Text color="secondary">Products sold together in one box, for one price.</Text>
          {comboRows.map((row, index) => (
            <VStack key={row.id} gap={2}>
              <ProductTypePicker
                label={`Product ${index + 1} in the box`}
                value={row.product}
                onChange={(value) => editRow(row.id, {product: value})}
              />
              <HStack gap={2} vAlign="end" wrap="wrap">
                <TextInput
                  label={`Normal price of product ${index + 1} (₹)`}
                  placeholder="e.g. 999"
                  value={row.price}
                  status={numberStatus(row.price)}
                  onChange={(value) => editRow(row.id, {price: value})}
                  onEnter={checkCombo}
                />
                {comboRows.length > 2 && (
                  <Button
                    label={`Remove product ${index + 1}`}
                    variant="ghost"
                    onClick={() => {
                      clearResults();
                      setComboRows((rows) => rows.filter((r) => r.id !== row.id));
                    }}
                  />
                )}
              </HStack>
            </VStack>
          ))}
          {comboRows.length < MAX_COMBO_ROWS && (
            <HStack>
              <Button
                label="Add another product"
                variant="secondary"
                onClick={() => {
                  clearResults();
                  setComboRows((rows) => [
                    ...rows,
                    {id: Math.max(...rows.map((r) => r.id)) + 1, product: null, price: ''},
                  ]);
                }}
              />
            </HStack>
          )}
          <TextInput
            label="Price of the whole box (₹)"
            placeholder="e.g. 1499"
            value={boxPrice}
            status={numberStatus(boxPrice)}
            onChange={edit(setBoxPrice)}
            onEnter={checkCombo}
          />
          {comboMissing && <Text color="secondary">{comboMissing}</Text>}
          <Button
            label="Check the box"
            variant="primary"
            isDisabled={Boolean(comboMissing)}
            isLoading={isBusy}
            onClick={checkCombo}
          />
          {comboResult && (
            <AnswerCard>
              <Text weight="semibold">{comboSentence(comboResult).text}</Text>
              {comboSentence(comboResult).tip && <Text>{comboSentence(comboResult).tip}</Text>}
              {comboHints.map((hint) => (
                <Text key={hint}>{hint}</Text>
              ))}
              <CADetailsDisclosure
                details={`Worked out for a customer in your own state. A box with different rates is a mixed supply (CGST Section 8(b)). Tax codes: ${(comboResult.items || []).map((i) => i.hsn_code).join(', ')}.`}
              />
            </AnswerCard>
          )}
        </VStack>
      )}

      {error && <Text role="alert">{error}</Text>}
    </VStack>
  );
}
