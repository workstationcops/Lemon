import {useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Divider} from '@astryxdesign/core/Divider';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {listSalesOrders, saveSalesOrderFixes} from '../lib/api';
import {formatInr, INDIAN_STATES} from '../lib/constants';
import type {
  ExportChoice,
  OrderFixKind,
  SalesOrderFix,
  SalesOrderItemOption,
  SalesOrderRecord,
} from '../lib/types';
import {savedMessage} from './ProductCodesForm';

const PAGE_SIZE = 20;
const MAX_ORDERS = 200;

const EXPORT_OPTIONS = [
  {value: 'with_tax', label: 'I charged GST on these orders'},
  {value: 'without_tax', label: 'I export under LUT, without GST'},
];

const ZERO_GST_OPTIONS = [
  {value: 'free', label: 'No, they are tax free'},
  {value: 'due', label: 'Yes, it is part of the price'},
];

/** Which product a GST question is about, for example "Face serum: 5% charged, 18% is right". */
function gstNote(option: SalesOrderItemOption, fix: OrderFixKind): string {
  const name = option.title || option.product_key;
  const {charged_rate_pct: charged, known_rate_pct: known} = option;
  if (charged === '0') {
    return known === '0' ? '' : `${name}: sold without GST`;
  }
  const isWrong =
    charged &&
    known &&
    ((fix === 'gst_too_low' && Number(known) > Number(charged)) ||
      (fix === 'gst_too_high' && Number(known) < Number(charged)));
  if (isWrong) {
    return `${name}: ${charged}% charged, ${known}% is right`;
  }
  return '';
}

function formatOrderDate(raw: string | undefined): string {
  if (!raw) {
    return '';
  }
  const date = new Date(raw);
  if (Number.isNaN(date.getTime())) {
    return raw;
  }
  return date.toLocaleDateString('en-IN', {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
    ...(raw.length === 10 ? {timeZone: 'UTC'} : {}),
  });
}

interface OrderFixFormProps {
  fix: OrderFixKind;
  orderIds: string[];
  totalCount: number;
  returnPeriod: string;
  onSaved: () => Promise<void>;
}

export function OrderFixForm({
  fix,
  orderIds,
  totalCount,
  returnPeriod,
  onSaved,
}: OrderFixFormProps) {
  const showToast = useToast();
  const [orders, setOrders] = useState<SalesOrderRecord[]>([]);
  const [values, setValues] = useState<Record<string, string>>({});
  const [noGstin, setNoGstin] = useState<Record<string, boolean>>({});
  const [exportChoice, setExportChoice] = useState<ExportChoice | ''>('');
  const [isForAll, setIsForAll] = useState(true);
  const [shown, setShown] = useState(PAGE_SIZE);
  const [isLoading, setIsLoading] = useState(true);
  const [isSaving, setIsSaving] = useState(false);
  const [loadError, setLoadError] = useState('');
  const [saveError, setSaveError] = useState('');

  async function loadOrders() {
    setIsLoading(true);
    const res = await listSalesOrders(returnPeriod, orderIds.slice(0, MAX_ORDERS));
    setIsLoading(false);
    if (!res.ok) {
      setLoadError(res.data.error || res.error || 'Could not load these orders.');
      return;
    }
    setLoadError('');
    setOrders(res.data.orders || []);
  }

  useEffect(() => {
    void loadOrders();
  }, []);

  function setValue(orderId: string, value: string) {
    setValues((prev) => ({...prev, [orderId]: value}));
  }

  function rowFix(order: SalesOrderRecord): SalesOrderFix | null {
    const id = order.order_id;
    const value = (values[id] || '').trim();
    if (fix === 'buyer_state') {
      return value ? {order_id: id, buyer_state: value} : null;
    }
    if (fix === 'buyer_gstin') {
      if (noGstin[id]) {
        return {order_id: id, no_buyer_gstin: true};
      }
      const typed = value.toUpperCase();
      return typed && typed !== (order.buyer_gstin || '').trim().toUpperCase()
        ? {order_id: id, buyer_gstin: typed}
        : null;
    }
    if (fix === 'zero_gst') {
      if (value === 'free') {
        return {order_id: id, zero_gst_confirmed: true};
      }
      return value === 'due' ? {order_id: id, gst_in_price: true} : null;
    }
    if (fix === 'gst_too_low') {
      return value ? {order_id: id, gst_in_price: true} : null;
    }
    if (fix === 'gst_too_high') {
      return value ? {order_id: id, charged_gst_confirmed: true} : null;
    }
    if (fix === 'refund_item') {
      return value ? {order_id: id, refund_item: value} : null;
    }
    return null;
  }

  function buildFixes(): SalesOrderFix[] {
    if (orders.length === 0) {
      return [];
    }
    if (fix === 'export_choice') {
      if (!exportChoice) {
        return [];
      }
      return isForAll
        ? [{order_id: '*', export_choice: exportChoice}]
        : orders.map((order) => ({order_id: order.order_id, export_choice: exportChoice}));
    }
    return orders.flatMap((order) => rowFix(order) ?? []);
  }

  const fixes = buildFixes();

  function setAll(value: string) {
    setValues(Object.fromEntries(orders.map((order) => [order.order_id, value])));
  }

  /** The answer all orders share, or '' when they differ. */
  const firstAnswer = values[orders[0]?.order_id ?? ''] ?? '';
  const answerForAll = orders.every((order) => (values[order.order_id] ?? '') === firstAnswer)
    ? firstAnswer
    : '';

  async function handleSave() {
    setIsSaving(true);
    setSaveError('');
    const res = await saveSalesOrderFixes(fixes);
    if (!res.ok || res.safeEndState === 'hard_integrity_block') {
      setSaveError(res.data.error || res.error || 'Could not save. Nothing was changed.');
      setIsSaving(false);
      return;
    }
    showToast({
      body: savedMessage(res.data.affected_periods ?? [returnPeriod]),
      type: 'info',
      uniqueID: 'order-fix-saved',
    });
    setValues({});
    setNoGstin({});
    setExportChoice('');
    await onSaved();
    await loadOrders();
    setIsSaving(false);
  }

  function rowFacts(order: SalesOrderRecord): string {
    return [
      formatInr(order.total),
      fix === 'export_choice' && order.shipping_country ? `to ${order.shipping_country}` : '',
      fix === 'export_choice' && order.taxes ? `GST on the order ${formatInr(order.taxes)}` : '',
      fix === 'refund_item' && order.refunded_amount
        ? `Refunded ${formatInr(order.refunded_amount)}`
        : '',
    ]
      .filter(Boolean)
      .join(' · ');
  }

  function renderRowInput(order: SalesOrderRecord) {
    const id = order.order_id;
    if (fix === 'buyer_state') {
      return (
        <Selector
          label={`Delivery state for order ${id}`}
          options={INDIAN_STATES}
          value={values[id] || null}
          hasClear
          hasSearch
          onChange={(value) => setValue(id, value ?? '')}
        />
      );
    }
    if (fix === 'buyer_gstin') {
      return (
        <VStack gap={2}>
          <TextInput
            label={`Customer GST number for order ${id}`}
            value={values[id] ?? order.buyer_gstin ?? ''}
            isDisabled={Boolean(noGstin[id])}
            onChange={(value) => setValue(id, value)}
          />
          <CheckboxInput
            label="This customer has no GST number"
            value={Boolean(noGstin[id])}
            onChange={(checked) => setNoGstin((prev) => ({...prev, [id]: checked}))}
          />
        </VStack>
      );
    }
    if (fix === 'zero_gst') {
      return (
        <Selector
          label="Is GST due on these products?"
          options={ZERO_GST_OPTIONS}
          value={values[id] || null}
          hasClear
          onChange={(value) => setValue(id, value ?? '')}
        />
      );
    }
    if (fix === 'gst_too_low' || fix === 'gst_too_high') {
      return (
        <CheckboxInput
          label={
            fix === 'gst_too_low'
              ? 'Yes, the missing GST is due. Take it out of the price the customer paid.'
              : 'The tax code is right. I pay all the GST I charged.'
          }
          value={Boolean(values[id])}
          onChange={(checked) => setValue(id, checked ? 'yes' : '')}
        />
      );
    }
    if (fix === 'refund_item') {
      return (
        <Selector
          label="What came back?"
          options={[
            ...(order.item_options ?? []).map((option) => ({
              value: option.product_key,
              label: [
                option.title || option.product_key,
                option.amount ? formatInr(option.amount) : '',
              ]
                .filter(Boolean)
                .join(', '),
            })),
            {value: '*', label: 'A part of everything'},
          ]}
          value={values[id] || null}
          hasClear
          onChange={(value) => setValue(id, value ?? '')}
        />
      );
    }
    return null;
  }

  return (
    <VStack gap={3}>
      {loadError && (
        <Banner
          status="error"
          collapsible={false}
          title="Could not load these orders"
          description={loadError}
          endContent={
            <Button
              label="Try again"
              variant="ghost"
              size="sm"
              isLoading={isLoading}
              onClick={() => void loadOrders()}
            />
          }
        />
      )}
      {isLoading && orders.length === 0 && (
        <Text type="supporting" color="secondary">
          Loading the orders…
        </Text>
      )}
      {!isLoading && !loadError && orders.length === 0 && (
        <Text type="supporting" color="secondary">
          Lemon found no details for these orders.
        </Text>
      )}
      {totalCount > MAX_ORDERS && (
        <Text type="supporting" color="secondary">
          Showing {MAX_ORDERS} of {totalCount} orders.
        </Text>
      )}

      {fix === 'export_choice' && orders.length > 0 && (
        <VStack gap={2}>
          <Selector
            label="How did you sell these orders?"
            options={EXPORT_OPTIONS}
            value={exportChoice || null}
            hasClear
            onChange={(value) => setExportChoice((value ?? '') as ExportChoice | '')}
          />
          <CheckboxInput
            label="Use this for all my orders outside India"
            value={isForAll}
            onChange={setIsForAll}
          />
          <Text type="supporting" color="secondary">
            LUT is the letter you file once a year on the GST portal to export without GST.
          </Text>
        </VStack>
      )}
      {fix === 'zero_gst' && orders.length > 0 && (
        <Text type="supporting" color="secondary">
          If GST was forgotten, it is still due. Lemon then counts it as part of the price the
          customer paid. Turn on tax for these products in Shopify, so it does not happen again.
        </Text>
      )}
      {fix === 'gst_too_low' && orders.length > 0 && (
        <Text type="supporting" color="secondary">
          Is the tax code wrong? Then correct it under Product tax codes instead.
        </Text>
      )}
      {fix === 'gst_too_high' && orders.length > 0 && (
        <Text type="supporting" color="secondary">
          Is the tax code wrong? Then correct it under Product tax codes instead. Correct the
          tax in Shopify too, so that new orders are charged the right GST.
        </Text>
      )}
      {fix === 'zero_gst' && orders.length > 1 && (
        <Selector
          label="One answer for all these orders"
          options={ZERO_GST_OPTIONS}
          value={answerForAll || null}
          hasClear
          onChange={(value) => setAll(value ?? '')}
        />
      )}
      {(fix === 'gst_too_low' || fix === 'gst_too_high') && orders.length > 1 && (
        <CheckboxInput
          label="Yes for all these orders"
          value={Boolean(answerForAll)}
          onChange={(checked) => setAll(checked ? 'yes' : '')}
        />
      )}

      {orders.slice(0, shown).map((order) => (
        <VStack key={order.order_id} gap={2}>
          <VStack gap={0}>
            <Text weight="medium">
              {[order.order_id, formatOrderDate(order.order_date), order.customer]
                .filter(Boolean)
                .join(' · ')}
            </Text>
            {order.items && (
              <Text type="supporting" color="secondary">
                {order.items}
              </Text>
            )}
            <Text type="supporting" color="secondary" hasTabularNumbers>
              {rowFacts(order)}
            </Text>
            {(fix === 'zero_gst' || fix === 'gst_too_low' || fix === 'gst_too_high') &&
              (order.item_options ?? [])
                .map((option) => gstNote(option, fix))
                .filter(Boolean)
                .map((note, index) => <Text key={index}>{note}</Text>)}
          </VStack>
          {renderRowInput(order)}
          <Divider />
        </VStack>
      ))}

      {saveError && (
        <Banner
          status="error"
          collapsible={false}
          title="Could not save"
          description={saveError}
        />
      )}
      <HStack gap={2} wrap="wrap">
        <Button
          label="Save"
          variant="primary"
          isLoading={isSaving}
          isDisabled={fixes.length === 0}
          onClick={() => void handleSave()}
        />
        {orders.length > shown && (
          <Button
            label={`Show ${Math.min(PAGE_SIZE, orders.length - shown)} more`}
            variant="ghost"
            onClick={() => setShown((prev) => prev + PAGE_SIZE)}
          />
        )}
      </HStack>
    </VStack>
  );
}
