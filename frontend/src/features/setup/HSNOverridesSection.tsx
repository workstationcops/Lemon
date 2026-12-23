import {useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {Divider} from '@astryxdesign/core/Divider';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {ProductCodesForm} from '../../components/ProductCodesForm';
import {
  deleteHsnOverride,
  listHsnOverrides,
  saveHsnOverride,
} from '../../lib/api';
import type {HsnOverrideRecord} from '../../lib/types';

function rateFractionToPct(raw?: string | null): string {
  const value = Number(raw || '');
  if (!Number.isFinite(value)) {
    return '';
  }
  return String(Number((value * 100).toFixed(4)));
}

export function HSNOverridesSection() {
  const [overrides, setOverrides] = useState<HsnOverrideRecord[]>([]);
  const [sku, setSku] = useState('');
  const [hsnCode, setHsnCode] = useState('');
  const [description, setDescription] = useState('');
  const [uqc, setUqc] = useState('');
  const [ratePct, setRatePct] = useState('');
  const [notes, setNotes] = useState('');
  const [productsVersion, setProductsVersion] = useState(0);
  const [removingSku, setRemovingSku] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');

  async function loadOverrides() {
    setIsLoading(true);
    const res = await listHsnOverrides();
    setIsLoading(false);
    if (!res.ok) {
      setError(res.error || 'Could not load saved tax codes.');
      return;
    }
    setOverrides(res.data.overrides || []);
    setError('');
  }

  useEffect(() => {
    void loadOverrides();
  }, []);

  function clearForm() {
    setSku('');
    setHsnCode('');
    setDescription('');
    setUqc('');
    setRatePct('');
    setNotes('');
  }

  async function handleSave() {
    const cleanSku = sku.trim();
    const cleanHsn = hsnCode.trim();
    if (!cleanSku) {
      setError('Enter a product SKU first.');
      return;
    }
    if (!/^\d{4}(\d{2}){0,2}$/.test(cleanHsn)) {
      setError('Enter a tax code with 4, 6 or 8 digits.');
      return;
    }
    const payload: {
      sku: string;
      hsn_code: string;
      description: string;
      uqc: string;
      notes: string;
      custom_gst_rate?: string;
    } = {
      sku: cleanSku,
      hsn_code: cleanHsn,
      description: description.trim(),
      uqc: uqc.trim(),
      notes: notes.trim(),
    };
    const rateText = ratePct.trim();
    if (rateText) {
      if (!/^\d+(\.\d+)?$/.test(rateText)) {
        setError('The GST rate must be a number such as 5 or 18.');
        return;
      }
      const fraction = Number(rateText) / 100;
      if (!Number.isFinite(fraction) || fraction < 0 || fraction > 1) {
        setError('The GST rate must be between 0 and 100 percent.');
        return;
      }
      payload.custom_gst_rate = fraction.toFixed(4);
    }
    setIsSaving(true);
    setError('');
    setMessage('');
    const res = await saveHsnOverride(payload);
    setIsSaving(false);
    if (!res.ok) {
      setError(res.error || 'Could not save this tax code.');
      return;
    }
    setMessage(`Saved tax code ${cleanHsn} for SKU ${cleanSku}.`);
    clearForm();
    setProductsVersion((prev) => prev + 1);
    await loadOverrides();
  }

  async function handleRemove(record: HsnOverrideRecord) {
    setError('');
    setMessage('');
    setRemovingSku(record.sku);
    const res = await deleteHsnOverride(record.sku);
    if (!res.ok && res.status !== 404) {
      setError(res.error || `Could not remove the tax code for ${record.sku}.`);
      setRemovingSku('');
      return;
    }
    setMessage(`Removed the tax code for ${record.sku}.`);
    setProductsVersion((prev) => prev + 1);
    await loadOverrides();
    setRemovingSku('');
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <VStack gap={0.5}>
          <Heading level={4}>Products and tax codes</Heading>
          <Text type="supporting" color="secondary">
            Your GST return needs a tax code (HSN) for the products you sell.
          </Text>
        </VStack>

        <ProductCodesForm key={productsVersion} onSaved={loadOverrides} />

        <Divider />

        {error && (
          <Banner
            status="error"
            collapsible={false}
            title="Could not update tax codes"
            description={error}
          />
        )}
        {message && (
          <Text type="supporting" color="secondary">
            {message}
          </Text>
        )}

        <VStack gap={2}>
          <HStack hAlign="between" vAlign="center" wrap="wrap">
            <Text weight="medium">Saved tax codes ({overrides.length})</Text>
            {isLoading && (
              <Text type="supporting" color="secondary">
                Loading…
              </Text>
            )}
          </HStack>
          {!isLoading && overrides.length === 0 && (
            <Text type="supporting" color="secondary">
              No tax codes saved yet.
            </Text>
          )}
          {overrides.map((record) => (
            <HStack
              key={record.override_id || record.sku}
              hAlign="between"
              vAlign="center"
              wrap="wrap"
              gap={2}>
              <VStack gap={0}>
                <Text weight="medium">
                  {record.hsn_code} · {record.description || record.sku}
                </Text>
                <Text type="supporting" color="secondary">
                  {[
                    record.description ? `SKU ${record.sku}` : '',
                    record.uqc ? `Unit ${record.uqc}` : '',
                    record.custom_gst_rate
                      ? `GST ${rateFractionToPct(record.custom_gst_rate)}%`
                      : '',
                    record.notes,
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                </Text>
              </VStack>
              <Button
                label="Remove"
                variant="ghost"
                size="sm"
                isLoading={removingSku === record.sku}
                isDisabled={removingSku !== ''}
                onClick={() => void handleRemove(record)}
              />
            </HStack>
          ))}
        </VStack>

        <Collapsible
          defaultIsOpen={false}
          trigger={<Text weight="medium">Add a code by hand</Text>}>
          <VStack gap={2} paddingBlockStart={2}>
            <HStack gap={2} wrap="wrap" vAlign="end">
              <TextInput
                label="Product SKU"
                placeholder="e.g. TEE-BLK-M"
                value={sku}
                onChange={setSku}
                width={170}
              />
              <TextInput
                label="Tax code (HSN)"
                placeholder="4, 6 or 8 digits"
                value={hsnCode}
                onChange={setHsnCode}
                width={150}
              />
              <TextInput
                label="Description (optional)"
                placeholder="Cotton T-shirt"
                value={description}
                onChange={setDescription}
                width={190}
              />
              <TextInput
                label="Unit code (optional)"
                placeholder="PCS"
                value={uqc}
                onChange={setUqc}
                width={150}
              />
              <TextInput
                label="GST rate % (optional)"
                placeholder="5"
                value={ratePct}
                onChange={setRatePct}
                width={150}
              />
              <TextInput
                label="Notes (optional)"
                value={notes}
                onChange={setNotes}
                width={240}
              />
            </HStack>
            <HStack>
              <Button
                label="Save this code"
                variant="secondary"
                size="sm"
                isLoading={isSaving}
                onClick={() => void handleSave()}
              />
            </HStack>
          </VStack>
        </Collapsible>
      </VStack>
    </Card>
  );
}
