import {useEffect, useState} from 'react';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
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
  const [editingSku, setEditingSku] = useState('');
  const [isLoading, setIsLoading] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [error, setError] = useState('');
  const [message, setMessage] = useState('');

  async function loadOverrides() {
    setIsLoading(true);
    const res = await listHsnOverrides();
    setIsLoading(false);
    if (!res.ok) {
      setError(res.error || 'Could not load saved HSN codes.');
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
    setEditingSku('');
  }

  function startEdit(record: HsnOverrideRecord) {
    setSku(record.sku);
    setHsnCode(record.hsn_code);
    setDescription(record.description || '');
    setUqc(record.uqc || '');
    setRatePct(rateFractionToPct(record.custom_gst_rate));
    setNotes(record.notes || '');
    setEditingSku(record.sku);
    setError('');
    setMessage('');
  }

  async function handleSave() {
    const cleanSku = sku.trim();
    const cleanHsn = hsnCode.trim();
    if (!cleanSku) {
      setError('Enter a product SKU first.');
      return;
    }
    if (!/^\d{4}(\d{2}){0,2}$/.test(cleanHsn)) {
      setError('Enter a 4, 6, or 8 digit HSN code.');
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
        setError('Custom GST rate must be a number such as 5 or 18.');
        return;
      }
      const fraction = Number(rateText) / 100;
      if (!Number.isFinite(fraction) || fraction < 0 || fraction > 1) {
        setError('Custom GST rate must be between 0 and 100 percent.');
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
      setError(res.error || 'Could not save this HSN code.');
      return;
    }
    setMessage(`Saved HSN ${cleanHsn} for SKU ${cleanSku}.`);
    clearForm();
    await loadOverrides();
  }

  async function handleDelete(record: HsnOverrideRecord) {
    setError('');
    setMessage('');
    const res = await deleteHsnOverride(record.sku);
    if (!res.ok && res.status !== 404) {
      setError(res.error || `Could not delete HSN code for ${record.sku}.`);
      return;
    }
    setMessage(`Deleted HSN code for SKU ${record.sku}.`);
    if (editingSku === record.sku) {
      clearForm();
    }
    await loadOverrides();
  }

  return (
    <Card padding={4} variant="muted">
      <VStack gap={3}>
        <VStack gap={0.5}>
          <Heading level={4}>Product HSN codes (for GST returns)</Heading>
          <Text type="supporting" color="secondary">
            Brands above ₹5 crore turnover must report 6-digit HSN codes on every tax invoice
            and GSTR-1. Add a SKU-to-HSN mapping here when your Shopify export lacks HSN codes.
          </Text>
        </VStack>

        <HStack gap={2} wrap="wrap" vAlign="end">
          <TextInput
            label="Product SKU"
            placeholder="e.g. TEE-BLK-M"
            value={sku}
            onChange={setSku}
            width={170}
          />
          <TextInput
            label="HSN code"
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
            label="UQC (optional)"
            placeholder="PCS"
            value={uqc}
            onChange={setUqc}
            width={100}
          />
          <TextInput
            label="GST rate % (optional)"
            placeholder="5"
            value={ratePct}
            onChange={setRatePct}
            width={150}
          />
        </HStack>

        <HStack gap={2} wrap="wrap" vAlign="end">
          <TextInput
            label="Notes (optional)"
            placeholder="Founder confirmed rate"
            value={notes}
            onChange={setNotes}
            width={320}
          />
          <Button
            label={editingSku ? 'Update HSN code' : 'Save HSN code'}
            variant="primary"
            size="sm"
            isLoading={isSaving}
            onClick={() => void handleSave()}
          />
          {editingSku && (
            <Button
              label="Cancel edit"
              variant="ghost"
              size="sm"
              onClick={clearForm}
            />
          )}
          <Button
            label="Refresh list"
            variant="secondary"
            size="sm"
            isLoading={isLoading}
            onClick={() => void loadOverrides()}
          />
        </HStack>

        {error && (
          <Banner
            status="error"
            collapsible={false}
            title="Could not update HSN codes"
            description={error}
          />
        )}
        {message && (
          <Text type="supporting" color="secondary">
            {message}
          </Text>
        )}

        <Divider />

        <VStack gap={2}>
          <HStack hAlign="between" vAlign="center" wrap="wrap">
            <Text weight="medium">Saved SKU HSN codes ({overrides.length})</Text>
            {isLoading && (
              <Text type="supporting" color="secondary">
                Loading…
              </Text>
            )}
          </HStack>
          {!isLoading && overrides.length === 0 && (
            <Text type="supporting" color="secondary">
              No SKU HSN codes saved yet. Add your first product above.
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
                  {record.hsn_code} · {record.sku}
                </Text>
                <Text type="supporting" color="secondary">
                  {[
                    record.description,
                    record.uqc ? `Unit ${record.uqc}` : '',
                    record.custom_gst_rate
                      ? `GST ${rateFractionToPct(record.custom_gst_rate)}%`
                      : '',
                    record.notes,
                  ]
                    .filter(Boolean)
                    .join(' · ') || 'HSN mapping saved'}
                </Text>
              </VStack>
              <HStack gap={2}>
                <Button
                  label="Edit"
                  variant="secondary"
                  size="sm"
                  onClick={() => startEdit(record)}
                />
                <Button
                  label="Delete"
                  variant="ghost"
                  size="sm"
                  onClick={() => void handleDelete(record)}
                />
              </HStack>
            </HStack>
          ))}
        </VStack>
      </VStack>
    </Card>
  );
}
