import {useRef, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {DateInput} from '@astryxdesign/core/DateInput';
import {Divider} from '@astryxdesign/core/Divider';
import {FormLayout} from '@astryxdesign/core/FormLayout';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import type {ISODateString} from '@astryxdesign/core/utils';
import {InvoicePreviewFrame} from '../../components/InvoicePreviewFrame';
import {ProductTypePicker, type ProductChoice} from '../../components/ProductTypePicker';
import {apiPost} from '../../lib/api';
import {INDIAN_STATES, formatInr, getTodayIsoDate} from '../../lib/constants';
import type {BrandProfile} from '../../lib/types';
import {ShownAnswer} from './HelperResult';
import {
  cleanNumber,
  isAboveZero,
  missingLine,
  nextInvoiceNumber,
  numberStatus,
  totalReaches,
} from './shared';

interface InvoiceRow {
  id: number;
  product: ProductChoice | null;
  name: string;
  quantity: string;
  price: string;
}

interface InvoiceResult {
  invoice_no?: string;
  grand_total?: string;
  html_preview?: string;
  validation_errors?: string[];
  warnings?: string[];
}

interface InvoiceHelperProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  onOpenSetup: () => void;
}

const MAX_ROWS = 10;
const ADDRESS_NEEDED_FROM = 50000;
const SAMPLE_GSTIN = '27AABCL1234C1Z4';
const NOT_IN_RETURN =
  'This sale is not in your monthly return. Lemon reads sales from your Shopify, Amazon and Flipkart files. Enter it in Shopify too, or give this invoice to your CA.';

const emptyRow = (id: number): InvoiceRow => ({
  id,
  product: null,
  name: '',
  quantity: '',
  price: '',
});

export function InvoiceHelper({profile, isSampleMode, onOpenSetup}: InvoiceHelperProps) {
  const brandKey = profile.brand_id || 'default';
  const lastNumberKey = `lemon.invoice.last-number.${brandKey}`;
  const addressKey = `lemon.invoice.address.${brandKey}`;
  // The sample brand has example values and never reads or writes what a real brand typed.
  const remembered = (key: string) => (isSampleMode ? '' : window.localStorage.getItem(key) || '');

  const [invoiceNo, setInvoiceNo] = useState(() =>
    isSampleMode ? 'LMN/2627/041' : nextInvoiceNumber(remembered(lastNumberKey)),
  );
  const [invoiceDate, setInvoiceDate] = useState(getTodayIsoDate());
  const [address, setAddress] = useState(() =>
    isSampleMode ? 'Lower Parel, Mumbai' : remembered(addressKey),
  );
  const [buyerName, setBuyerName] = useState(isSampleMode ? 'Aarav Retail Store' : '');
  const [buyerAddress, setBuyerAddress] = useState(isSampleMode ? 'Indiranagar, Bengaluru' : '');
  const [buyerState, setBuyerState] = useState(isSampleMode ? 'KA' : '');
  const [buyerGstin, setBuyerGstin] = useState('');
  const [rows, setRows] = useState<InvoiceRow[]>(() => [emptyRow(1)]);
  const [result, setResult] = useState<InvoiceResult | null>(null);
  const [error, setError] = useState('');
  const [isBusy, setIsBusy] = useState(false);
  const requestRef = useRef(0);

  const sellerGstin = isSampleMode
    ? profile.brand_gstin || SAMPLE_GSTIN
    : profile.brand_gstin.trim();

  if (!sellerGstin) {
    return (
      <VStack gap={3}>
        <Text>Add your GST number in Setup before you make a tax invoice.</Text>
        <HStack>
          <Button label="Open Setup" variant="primary" onClick={onOpenSetup} />
        </HStack>
      </VStack>
    );
  }

  // The invoice on screen belongs to what was typed; any change removes it.
  function clearResult() {
    requestRef.current += 1;
    setResult(null);
    setError('');
    setIsBusy(false);
  }

  function edit(setter: (value: string) => void) {
    return (value: string) => {
      clearResult();
      setter(value);
    };
  }

  function editRow(id: number, patch: (row: InvoiceRow) => Partial<InvoiceRow>) {
    clearResult();
    setRows((current) =>
      current.map((row) => (row.id === id ? {...row, ...patch(row)} : row)),
    );
  }

  const amounts = rows.map((row) => ({
    quantity: cleanNumber(row.quantity, 3),
    price: cleanNumber(row.price),
  }));
  const validLines = amounts.flatMap<[string, string]>(({quantity, price}) =>
    quantity !== null && price !== null ? [[quantity, price]] : [],
  );
  const needsBuyerAddress =
    buyerGstin.trim() !== '' || totalReaches(validLines, ADDRESS_NEEDED_FROM);
  const missing = missingLine([
    [invoiceNo.trim() !== '', 'the invoice number'],
    [invoiceDate !== '', 'the date'],
    [address.trim() !== '', 'your business address'],
    [buyerName.trim() !== '', "the customer's name"],
    [!needsBuyerAddress || buyerAddress.trim() !== '', "the customer's address"],
    [buyerState !== '', "the customer's state"],
    [rows.every((row) => row.product !== null), 'the product type'],
    [rows.every((row) => row.name.trim() !== ''), 'the product name'],
    [amounts.every((a) => isAboveZero(a.quantity)), 'the quantity'],
    [amounts.every((a) => isAboveZero(a.price)), 'the price'],
  ]);

  async function makeInvoice() {
    if (missing) {
      return;
    }
    clearResult();
    const request = requestRef.current;
    setIsBusy(true);
    const turnover = profile.prior_fy_turnover_inr;
    const res = await apiPost<InvoiceResult>('/api/v1/invoices/generate', {
      invoice_no: invoiceNo.trim(),
      invoice_date: invoiceDate,
      supplier_name: profile.brand_name,
      supplier_gstin: sellerGstin,
      supplier_address: address.trim(),
      supplier_state: profile.brand_state,
      buyer_name: buyerName.trim(),
      buyer_gstin: buyerGstin.trim().toUpperCase(),
      buyer_address: buyerAddress.trim(),
      buyer_state: buyerState,
      ...(turnover ? {aato_inr: turnover} : {}),
      items: rows.map((row, index) => ({
        sku: row.product?.sku || '',
        description: row.name.trim(),
        hsn_code: row.product?.hsnCode || '',
        quantity: amounts[index].quantity,
        mrp_inclusive: amounts[index].price,
        discount_amount: '0',
      })),
    });
    if (request !== requestRef.current) {
      return;
    }
    setIsBusy(false);
    if (res.data.html_preview) {
      if (!isSampleMode) {
        window.localStorage.setItem(lastNumberKey, invoiceNo.trim());
      }
      setResult(res.data);
    } else if (res.data.validation_errors?.length) {
      setResult(res.data);
    } else {
      setError(
        res.status === 0 && res.error
          ? res.error
          : 'Lemon could not make this invoice. Check the date and the numbers you typed.',
      );
    }
  }

  function startNext(number: string) {
    clearResult();
    setInvoiceNo(number);
    setBuyerName('');
    setBuyerAddress('');
    setBuyerState('');
    setBuyerGstin('');
    setRows([emptyRow(1)]);
  }

  const nextNumber = result?.html_preview ? nextInvoiceNumber(invoiceNo) : '';

  return (
    <VStack gap={4}>
      <FormLayout>
        <TextInput
          label="Invoice number"
          placeholder="e.g. INV/001"
          value={invoiceNo}
          onChange={edit(setInvoiceNo)}
        />
        <DateInput
          label="Invoice date"
          value={(invoiceDate || undefined) as ISODateString | undefined}
          onChange={(value) => edit(setInvoiceDate)(value || '')}
        />
        <TextInput
          label="Your business address"
          placeholder="Shop or office address, city, PIN"
          value={address}
          onChange={(value) => {
            edit(setAddress)(value);
            if (!isSampleMode) {
              window.localStorage.setItem(addressKey, value);
            }
          }}
        />
        <TextInput
          label="Customer or business name"
          value={buyerName}
          onChange={edit(setBuyerName)}
        />
        <TextInput
          label="Customer's address"
          isOptional={!needsBuyerAddress}
          description={
            needsBuyerAddress
              ? 'Needed for a customer with a GST number, or from ₹50,000.'
              : undefined
          }
          value={buyerAddress}
          onChange={edit(setBuyerAddress)}
        />
        <Selector
          label="Customer's state"
          placeholder="Choose a state"
          options={INDIAN_STATES}
          hasSearch
          value={buyerState || undefined}
          onChange={edit(setBuyerState)}
        />
        <TextInput
          label="Customer's GST number"
          isOptional
          placeholder="Leave empty for a customer without GST"
          value={buyerGstin}
          onChange={edit(setBuyerGstin)}
        />
      </FormLayout>

      {rows.map((row, index) => (
        <VStack key={row.id} gap={2}>
          <Divider />
          <ProductTypePicker
            label={`Product ${index + 1}`}
            value={row.product}
            onChange={(product) =>
              editRow(row.id, (current) => ({
                product,
                // The founder's own saved description is a fair start for the name.
                name: current.name || (product?.sku ? product.description : ''),
              }))
            }
          />
          <TextInput
            label={`Name of product ${index + 1} on the invoice`}
            placeholder="e.g. Rose face serum 30 ml"
            value={row.name}
            onChange={(value) => editRow(row.id, () => ({name: value}))}
          />
          <HStack gap={2} vAlign="end" wrap="wrap">
            <TextInput
              label={`Quantity of product ${index + 1}`}
              placeholder="e.g. 1"
              value={row.quantity}
              status={numberStatus(row.quantity, 3)}
              onChange={(value) => editRow(row.id, () => ({quantity: value}))}
              onEnter={() => void makeInvoice()}
            />
            <TextInput
              label={`Price per piece of product ${index + 1}, including GST (₹)`}
              placeholder="e.g. 999"
              value={row.price}
              status={numberStatus(row.price)}
              onChange={(value) => editRow(row.id, () => ({price: value}))}
              onEnter={() => void makeInvoice()}
            />
          </HStack>
          {rows.length > 1 && (
            <HStack>
              <Button
                label={`Remove product ${index + 1}`}
                variant="ghost"
                size="sm"
                onClick={() => {
                  clearResult();
                  setRows((current) => current.filter((r) => r.id !== row.id));
                }}
              />
            </HStack>
          )}
        </VStack>
      ))}
      {rows.length < MAX_ROWS && (
        <HStack>
          <Button
            label="Add another product"
            variant="secondary"
            onClick={() => {
              clearResult();
              setRows((current) => [
                ...current,
                emptyRow(Math.max(...current.map((r) => r.id)) + 1),
              ]);
            }}
          />
        </HStack>
      )}

      {missing && <Text color="secondary">{missing}</Text>}
      <Button
        label="Make the invoice"
        variant="primary"
        isDisabled={Boolean(missing)}
        isLoading={isBusy}
        onClick={() => void makeInvoice()}
      />
      {error && <Text role="alert">{error}</Text>}

      {result?.validation_errors && result.validation_errors.length > 0 && (
        <ShownAnswer>
          <Banner
            status="error"
            collapsible={false}
            title="No invoice was made"
            description={result.validation_errors.join(' ')}
          />
        </ShownAnswer>
      )}
      {result?.html_preview && (
        <ShownAnswer>
          <VStack gap={3}>
            <Heading level={4}>
              Invoice {result.invoice_no} · {formatInr(result.grand_total)}
            </Heading>
            {result.warnings && result.warnings.length > 0 && (
              <Banner
                status="warning"
                collapsible={false}
                title="Check before you send it"
                description={result.warnings.join(' ')}
              />
            )}
            <InvoicePreviewFrame html={result.html_preview} invoiceNo={result.invoice_no || ''} />
            <Text>{NOT_IN_RETURN}</Text>
            {nextNumber && (
              <HStack>
                <Button
                  label={`Start the next invoice (${nextNumber})`}
                  variant="secondary"
                  onClick={() => startNext(nextNumber)}
                />
              </HStack>
            )}
          </VStack>
        </ShownAnswer>
      )}
    </VStack>
  );
}
