import {useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Divider} from '@astryxdesign/core/Divider';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {listSalesProducts, saveSalesProducts} from '../lib/api';
import {formatInr, formatMonth} from '../lib/constants';
import type {SalesProduct, SalesProductUpdate} from '../lib/types';

export function formatMonthList(periods: string[]): string {
  const names = periods.map(formatMonth).filter(Boolean);
  if (names.length < 2) {
    return names[0] || '';
  }
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`;
}

export function savedMessage(periods: string[]): string {
  const months = formatMonthList(periods);
  if (!months) {
    return 'Saved.';
  }
  return `Saved. ${months} ${periods.length > 1 ? 'are' : 'is'} calculated again.`;
}

const RATE_OPTIONS = ['0', '0.25', '1.5', '3', '5', '18', '40'];
const AS_IN_SHOPIFY = 'shopify';

function cleanRate(raw: string | null | undefined): string {
  const value = String(raw ?? '').trim();
  if (!value) {
    return AS_IN_SHOPIFY;
  }
  return value.includes('.') ? value.replace(/0+$/, '').replace(/\.$/, '') : value;
}

interface Draft {
  code: string;
  rate: string;
}

function savedDraft(product: SalesProduct): Draft {
  return {code: product.hsn_code || '', rate: cleanRate(product.gst_rate_pct)};
}

interface ProductCodesFormProps {
  returnPeriod?: string;
  onlyMissing?: boolean;
  onSaved: () => void | Promise<void>;
}

export function ProductCodesForm({returnPeriod, onlyMissing, onSaved}: ProductCodesFormProps) {
  const showToast = useToast();
  const [products, setProducts] = useState<SalesProduct[]>([]);
  const [minDigits, setMinDigits] = useState(4);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [codeErrors, setCodeErrors] = useState<Record<string, string>>({});
  const [search, setSearch] = useState('');
  const [isLoading, setIsLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [saveError, setSaveError] = useState('');

  async function loadProducts() {
    setIsLoading(true);
    const res = await listSalesProducts(returnPeriod);
    setIsLoading(false);
    if (!res.ok) {
      setLoadError(res.data.error || res.error || 'Could not load your products.');
      return;
    }
    setLoadError('');
    setProducts(res.data.products || []);
    setMinDigits(res.data.min_digits || 4);
  }

  useEffect(() => {
    void loadProducts();
  }, [returnPeriod]);

  const listed = products
    .filter((product) => !onlyMissing || product.needs_code)
    .sort((a, b) => Number(Boolean(b.needs_code)) - Number(Boolean(a.needs_code)));
  const needle = search.trim().toLowerCase();
  const visible = needle
    ? listed.filter((product) =>
        `${product.title || ''} ${product.sku || ''}`.toLowerCase().includes(needle),
      )
    : listed;
  const changed = listed.filter((product) => {
    const draft = drafts[product.product_key];
    const saved = savedDraft(product);
    return Boolean(draft) && (draft.code.trim() !== saved.code || draft.rate !== saved.rate);
  });

  function updateDraft(product: SalesProduct, patch: Partial<Draft>) {
    setDrafts((prev) => ({
      ...prev,
      [product.product_key]: {...(prev[product.product_key] || savedDraft(product)), ...patch},
    }));
    setCodeErrors((prev) => ({...prev, [product.product_key]: ''}));
  }

  async function handleSave() {
    const errors: Record<string, string> = {};
    const wrong: string[] = [];
    const items: SalesProductUpdate[] = changed.map((product) => {
      const draft = drafts[product.product_key];
      const code = draft.code.trim();
      const needed = product.min_digits || minDigits;
      if (!/^(\d{4}|\d{6}|\d{8})$/.test(code) || code.length < needed) {
        errors[product.product_key] =
          needed > 4
            ? `Type a code with at least ${needed} digits.`
            : 'Type a code with 4, 6 or 8 digits.';
        wrong.push(product.title || product.sku || product.product_key);
      }
      // A rate Lemon only read or guessed is not saved unless the founder picks it.
      const keepsRate =
        draft.rate !== savedDraft(product).rate || product.hsn_source === 'founder';
      return {
        product_key: product.product_key,
        sku: product.sku || '',
        title: product.title || '',
        hsn_code: code,
        ...(keepsRate && draft.rate !== AS_IN_SHOPIFY ? {gst_rate_pct: draft.rate} : {}),
      };
    });
    setCodeErrors(errors);
    if (wrong.length > 0) {
      setSaveError(`Nothing was saved. Check the tax code for: ${wrong.join(', ')}.`);
      return;
    }
    setIsSaving(true);
    setSaveError('');
    const res = await saveSalesProducts(items);
    if (!res.ok || res.safeEndState === 'hard_integrity_block') {
      setSaveError(res.data.error || res.error || 'Could not save. Nothing was changed.');
      setIsSaving(false);
      return;
    }
    showToast({
      body: savedMessage(res.data.affected_periods ?? (returnPeriod ? [returnPeriod] : [])),
      type: 'info',
      uniqueID: 'product-codes-saved',
    });
    setDrafts({});
    await loadProducts();
    await onSaved();
    setIsSaving(false);
  }

  return (
    <VStack gap={3}>
      {loadError && (
        <Banner
          status="error"
          collapsible={false}
          title="Could not load your products"
          description={loadError}
          endContent={
            <Button
              label="Try again"
              variant="ghost"
              size="sm"
              isLoading={isLoading}
              onClick={() => void loadProducts()}
            />
          }
        />
      )}
      {isLoading && listed.length === 0 && (
        <Text type="supporting" color="secondary">
          Loading your products…
        </Text>
      )}
      {!isLoading && !loadError && listed.length === 0 && (
        <Text type="supporting" color="secondary">
          {onlyMissing && products.length > 0
            ? 'Every product has a tax code.'
            : 'No products yet. Upload your Shopify orders first.'}
        </Text>
      )}
      {listed.length > 15 && (
        <TextInput label="Search products" value={search} onChange={setSearch} />
      )}
      {visible.map((product) => {
        const draft = drafts[product.product_key] || savedDraft(product);
        const rates =
          draft.rate === AS_IN_SHOPIFY || RATE_OPTIONS.includes(draft.rate)
            ? RATE_OPTIONS
            : [...RATE_OPTIONS, draft.rate];
        const codeError = codeErrors[product.product_key];
        const orders = product.orders_count ?? 0;
        return (
          <VStack key={product.product_key} gap={2}>
            <VStack gap={0}>
              <Text weight="medium">{product.title || product.sku || product.product_key}</Text>
              <Text type="supporting" color="secondary" hasTabularNumbers>
                {[
                  product.sku ? `SKU ${product.sku}` : '',
                  `${orders} ${orders === 1 ? 'order' : 'orders'}, ${formatInr(product.sales_value)}`,
                ]
                  .filter(Boolean)
                  .join(' · ')}
              </Text>
            </VStack>
            <HStack gap={2} wrap="wrap" vAlign="start">
              <TextInput
                label="Tax code (HSN)"
                value={draft.code}
                onChange={(code) => updateDraft(product, {code})}
                status={codeError ? {type: 'error', message: codeError} : undefined}
                width={180}
              />
              <Selector
                label="GST rate"
                options={[
                  ...rates.map((rate) => ({value: rate, label: `${rate}%`})),
                  {value: AS_IN_SHOPIFY, label: 'As in Shopify'},
                ]}
                value={draft.rate}
                onChange={(rate) => rate && updateDraft(product, {rate})}
                width={180}
              />
            </HStack>
            {product.hsn_source === 'lemon_guess' && (
              <Text type="supporting" color="secondary">
                Lemon's guess. Check it.
              </Text>
            )}
            <Divider />
          </VStack>
        );
      })}
      {saveError && (
        <Banner
          status="error"
          collapsible={false}
          title="Could not save the tax codes"
          description={saveError}
        />
      )}
      {listed.length > 0 && (
        <HStack>
          <Button
            label="Save"
            variant="primary"
            isLoading={isSaving}
            isDisabled={changed.length === 0}
            onClick={() => void handleSave()}
          />
        </HStack>
      )}
    </VStack>
  );
}
