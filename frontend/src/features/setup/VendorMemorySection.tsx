import {useEffect, useState} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Collapsible} from '@astryxdesign/core/Collapsible';
import {List, ListItem} from '@astryxdesign/core/List';
import {Selector} from '@astryxdesign/core/Selector';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Switch} from '@astryxdesign/core/Switch';
import {Heading, Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {useToast} from '@astryxdesign/core/Toast';
import {
  FOUNDER_CATEGORY_OPTIONS,
  RCM_CHOICE_OPTIONS,
} from '../../components/BillEditForm';
import {StatusText} from '../../components/StatusText';
import {
  deleteVendorMemory,
  listVendorMemory,
  saveVendorMemory,
} from '../../lib/api';
import type {BrandProfile, VendorMemoryRecord} from '../../lib/types';

interface VendorMemorySectionProps {
  profile: BrandProfile;
}

const TDS_SECTION_OPTIONS = [
  {value: '', label: 'No TDS'},
  {value: '194I_LAND', label: 'Sec 194I — Rent (10%)'},
  {value: '194C', label: 'Sec 194C — Contractor / Courier / Ads (1% / 2%)'},
  {value: '194J_PROF', label: 'Sec 194J — Professional fees (10%)'},
  {value: '194J_TECH', label: 'Sec 194J — Technical services (2%)'},
  {value: '194H', label: 'Sec 194H — Commission (2%)'},
  {value: '195', label: 'Sec 195 — Foreign payment'},
];

export function VendorMemorySection({profile}: VendorMemorySectionProps) {
  const showToast = useToast();
  const [items, setItems] = useState<VendorMemoryRecord[]>([]);
  const [search, setSearch] = useState('');
  const [vendorName, setVendorName] = useState('');
  const [vendorGstin, setVendorGstin] = useState('');
  const [friendlyLabel, setFriendlyLabel] = useState('');
  const [category, setCategory] = useState('other_overhead');
  const [claimCredit, setClaimCredit] = useState(true);
  const [rcmChoice, setRcmChoice] = useState('none');
  const [tdsSection, setTdsSection] = useState('');
  const [autoConfirm, setAutoConfirm] = useState(false);
  const [isSaving, setIsSaving] = useState(false);

  async function refreshList(q = search) {
    const res = await listVendorMemory(q);
    if (res.ok && res.data.items) {
      setItems(res.data.items);
    }
  }

  useEffect(() => {
    void refreshList('');
  }, [profile.brand_id]);

  async function handleSaveRule() {
    if (!vendorName.trim()) {
      showToast({
        body: 'Enter a supplier name (for example Swiggy, Landlord, or BlueDart).',
        type: 'error',
        uniqueID: 'vm-name-req',
      });
      return;
    }
    setIsSaving(true);
    const res = await saveVendorMemory({
      vendor_name: vendorName.trim(),
      vendor_gstin: vendorGstin.trim().toUpperCase(),
      friendly_label: friendlyLabel.trim(),
      expense_category: category || null,
      claim_credit: category === 'blocked_sec_17_5' ? false : claimCredit,
      rcm_choice: rcmChoice && rcmChoice !== 'none' ? rcmChoice : 'none',
      tds_applicable: Boolean(tdsSection),
      tds_section: tdsSection || null,
      auto_confirm: autoConfirm,
    });
    setIsSaving(false);
    if (!res.ok) {
      showToast({
        body: res.data.error || res.error || 'Could not save this supplier.',
        type: 'error',
        uniqueID: 'vm-save-err',
      });
      return;
    }
    setVendorName('');
    setVendorGstin('');
    setFriendlyLabel('');
    setTdsSection('');
    setAutoConfirm(false);
    showToast({
      body: `Remembered ${res.data.item?.vendor_name || vendorName} for next month.`,
      type: 'info',
      uniqueID: 'vm-save-ok',
    });
    await refreshList(search);
  }

  async function handleForget(item: VendorMemoryRecord) {
    const res = await deleteVendorMemory(item.memory_id);
    if (res.ok) {
      showToast({
        body: `Forgot saved rule for ${item.vendor_name}.`,
        type: 'info',
        uniqueID: `vm-del-${item.memory_id}`,
      });
      await refreshList(search);
    }
  }

  return (
    <Card id="vendor-memory" padding={4} variant="muted">
      <VStack gap={3}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={4}>Suppliers Lemon knows</Heading>
            <Text type="supporting" color="secondary">
              Lemon books the next bill of a supplier the way you answered the last time. Forget one
              and Lemon asks again.
            </Text>
          </VStack>
          <StatusText
            variant={items.length > 0 ? 'success' : 'neutral'}
            label={`${items.length} remembered`}
          />
        </HStack>

        {items.length > 0 && (
          <>
            <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>

              <TextInput
                label="Search suppliers"
                isLabelHidden
                placeholder="Search a supplier…"
                value={search}
                onChange={(v) => {
                  setSearch(v);
                  void refreshList(v);
                }}
                width={200}
              />
            </HStack>
            <List density="compact" hasDividers>
              {items.map((item) => (
                <ListItem
                  key={item.memory_id}
                  label={item.vendor_name}
                  description={`${item.friendly_label || 'Saved rule'}${
                    item.vendor_gstin ? ` · ${item.vendor_gstin}` : ''
                  }${item.times_applied > 0 ? ` · Pre-filled ${item.times_applied}×` : ''}`}
                  endContent={
                    <HStack gap={2} vAlign="center">
                      {item.tds_applicable && item.tds_section && (
                        <Badge label="TDS reminder" variant="neutral" />
                      )}
                      {!item.claim_credit && <Badge label="No credit" variant="warning" />}
                      <Button
                        label="Forget"
                        variant="ghost"
                        size="sm"
                        onClick={() => void handleForget(item)}
                      />
                    </HStack>
                  }
                />
              ))}
            </List>
          </>
        )}
        <Collapsible
          defaultIsOpen={false}
          trigger={<Text weight="medium">Add one by hand</Text>}>
          <VStack gap={3} paddingBlockStart={2}>
              <HStack gap={2} vAlign="end" wrap="wrap">
                <TextInput
                  label="Supplier name"
                  placeholder="For example Swiggy"
                  value={vendorName}
                  onChange={setVendorName}
                  width={210}
                />
                <TextInput
                  label="GST number (optional)"
                  placeholder="15 characters"
                  value={vendorGstin}
                  onChange={setVendorGstin}
                  width={185}
                />
                <TextInput
                  label="Short note"
                  placeholder="e.g. Team meal, no credit"
                  value={friendlyLabel}
                  onChange={setFriendlyLabel}
                  width={210}
                />
              </HStack>

              <HStack gap={2} vAlign="end" wrap="wrap">
                <Selector
                  label="Expense type"
                  options={FOUNDER_CATEGORY_OPTIONS}
                  value={category}
                  onChange={(v) => {
                    if (!v) return;
                    setCategory(v);
                    if (v === 'blocked_sec_17_5') {
                      setClaimCredit(false);
                    }
                  }}
                />
                <Selector
                  label="Reverse charge"
                  options={RCM_CHOICE_OPTIONS}
                  value={rcmChoice}
                  onChange={(v) => v && setRcmChoice(v)}
                />
                <Selector
                  label="TDS reminder"
                  options={TDS_SECTION_OPTIONS}
                  value={tdsSection}
                  onChange={(v) => setTdsSection(v ?? '')}
                />
              </HStack>

              <HStack gap={4} vAlign="center" wrap="wrap">
                <Switch
                  label="Claim GST credit"
                  value={category === 'blocked_sec_17_5' ? false : claimCredit}
                  isDisabled={category === 'blocked_sec_17_5'}
                  onChange={setClaimCredit}
                />
                <Switch
                  label="Book clean bills of this supplier without asking"
                  value={autoConfirm}
                  onChange={setAutoConfirm}
                />
                <Button
                  label="Save"
                  variant="secondary"
                  size="sm"
                  isLoading={isSaving}
                  onClick={() => void handleSaveRule()}
                />
              </HStack>
          </VStack>
        </Collapsible>
      </VStack>
    </Card>
  );
}
