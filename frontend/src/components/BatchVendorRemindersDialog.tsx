import {useEffect, useMemo, useState} from 'react';
import {Badge} from '@astryxdesign/core/Badge';
import {Banner} from '@astryxdesign/core/Banner';
import {Button} from '@astryxdesign/core/Button';
import {CheckboxInput} from '@astryxdesign/core/CheckboxInput';
import {Divider} from '@astryxdesign/core/Divider';
import {EmptyState} from '@astryxdesign/core/EmptyState';
import {List, ListItem} from '@astryxdesign/core/List';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {StatusDot} from '@astryxdesign/core/StatusDot';
import {Tab, TabList} from '@astryxdesign/core/TabList';
import {Text} from '@astryxdesign/core/Text';
import {useClipboard} from '@astryxdesign/core/hooks';
import {useToast} from '@astryxdesign/core/Toast';
import {getBatchVendorReminders, logVendorNudges} from '../lib/api';
import {formatIndiaDay, formatInr} from '../lib/constants';
import type {BatchVendorRemindersResponse, SupplierReminderGroup} from '../lib/types';
import {AppDialog} from './AppDialog';

interface BatchVendorRemindersDialogProps {
  isOpen: boolean;
  onClose: () => void;
  onUpdated: () => Promise<void>;
}

type FilterMode = 'pending' | 'nudged' | 'all';

export function BatchVendorRemindersDialog({
  isOpen,
  onClose,
  onUpdated,
}: BatchVendorRemindersDialogProps) {
  const showToast = useToast();
  const clipboard = useClipboard();
  const [data, setData] = useState<BatchVendorRemindersResponse | null>(null);
  const [filter, setFilter] = useState<FilterMode>('pending');
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);
  const [isLoading, setIsLoading] = useState(false);
  const [isLogging, setIsLogging] = useState(false);
  const [loadError, setLoadError] = useState('');

  async function refresh() {
    setIsLoading(true);
    const res = await getBatchVendorReminders();
    setIsLoading(false);
    setLoadError(res.ok ? '' : res.error || 'Could not load the reminders. Try again.');
    if (res.ok) {
      setData(res.data);
      const pending = res.data.suppliers
        .filter((s) => s.nudge_status !== 'nudged')
        .map((s) => s.supplier_key);
      setSelectedKeys(pending);
    }
  }

  useEffect(() => {
    if (isOpen) {
      void refresh();
    }
  }, [isOpen]);

  const visibleSuppliers = useMemo(() => {
    const all = data?.suppliers ?? [];
    if (filter === 'pending') {
      return all.filter((s) => s.nudge_status !== 'nudged');
    }
    if (filter === 'nudged') {
      return all.filter((s) => s.nudge_status === 'nudged');
    }
    return all;
  }, [data, filter]);

  function toggleSupplier(key: string, checked: boolean) {
    setSelectedKeys((prev) =>
      checked ? (prev.includes(key) ? prev : [...prev, key]) : prev.filter((k) => k !== key),
    );
  }

  async function logForSuppliers(
    groups: SupplierReminderGroup[],
    channel: 'whatsapp' | 'email',
  ) {
    if (groups.length === 0) return;
    const items = groups.flatMap((group) =>
      group.invoices.map((inv) => ({
        return_period: inv.return_period || group.return_periods[0] || '',
        vendor_gstin: group.vendor_gstin,
        vendor_name: group.vendor_name,
        invoice_no: inv.invoice_no,
        channel,
        stuck_itc: inv.stuck_itc,
      })),
    );
    setIsLogging(true);
    const res = await logVendorNudges(items);
    setIsLogging(false);
    if (!res.ok) {
      showToast({
        body: res.data.error || res.error || 'Could not record supplier reminder.',
        type: 'error',
        uniqueID: 'batch-nudge-err',
      });
      return;
    }
    if (res.data.reminders) {
      setData(res.data.reminders);
      setSelectedKeys(
        res.data.reminders.suppliers
          .filter((s) => s.nudge_status !== 'nudged')
          .map((s) => s.supplier_key),
      );
    }
    showToast({
      body: `Saved: you reminded ${groups.length === 1 ? groups[0].vendor_name : `${groups.length} suppliers`} by ${
        channel === 'whatsapp' ? 'WhatsApp' : 'email'
      }.`,
      type: 'info',
      uniqueID: `batch-nudge-ok-${channel}`,
    });
    await onUpdated();
  }

  async function copyAllPending() {
    if (!data?.combined_batch_copy_text) return;
    await clipboard.copy(data.combined_batch_copy_text);
    showToast({
      body: 'Copied. Mark them as reminded once you have sent them.',
      type: 'info',
      uniqueID: 'batch-copy-all',
    });
  }

  const selectedGroups = (data?.suppliers ?? []).filter((s) =>
    selectedKeys.includes(s.supplier_key),
  );

  return (
    <AppDialog
      title="Remind suppliers about GST"
      isOpen={isOpen}
      onClose={onClose}
      width={680}>
      <VStack gap={3}>
        <Text color="secondary">
          {loadError ||
            data?.plain_english_summary ||
            (isLoading ? 'Loading supplier reminders…' : 'No supplier needs a reminder.')}
        </Text>

        {data && data.total_suppliers > 0 && (
          <>
            <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
              <TabList
                value={filter}
                onChange={(v) => setFilter(v as FilterMode)}>
                <Tab
                  value="pending"
                  label="To remind"
                  endContent={
                    <Badge
                      label={String(data.not_nudged_count + data.followup_due_count)}
                      variant="warning"
                    />
                  }
                />
                <Tab
                  value="nudged"
                  label="Reminded"
                  endContent={
                    <Badge label={String(data.already_nudged_count)} variant="neutral" />
                  }
                />
                <Tab value="all" label={`All (${data.total_suppliers})`} />
              </TabList>

              {data.combined_batch_copy_text && (
                <Button
                  label="Copy all messages"
                  variant="secondary"
                  size="sm"
                  onClick={() => void copyAllPending()}
                />
              )}
            </HStack>

            {selectedGroups.length > 0 && (
              <Banner
                status="info"
                collapsible={false}
                title={`${selectedGroups.length} supplier${selectedGroups.length === 1 ? '' : 's'} selected`}
                description="After you send the messages, mark them here. Lemon tells you when to ask again."
                endContent={
                  <HStack gap={2} wrap="wrap">
                    <Button
                      label="Sent on WhatsApp"
                      variant="primary"
                      size="sm"
                      isLoading={isLogging}
                      onClick={() => void logForSuppliers(selectedGroups, 'whatsapp')}
                    />
                    <Button
                      label="Sent by email"
                      variant="secondary"
                      size="sm"
                      isLoading={isLogging}
                      onClick={() => void logForSuppliers(selectedGroups, 'email')}
                    />
                  </HStack>
                }
              />
            )}

            <Divider />

            {visibleSuppliers.length === 0 ? (
              <EmptyState
                title="Nobody here"
                description={
                  filter === 'pending'
                    ? 'You reminded every supplier in the last few days.'
                    : 'You have not reminded anyone yet.'
                }
              />
            ) : (
              <List density="spacious" hasDividers>
                {visibleSuppliers.map((sup) => {
                  const isChecked = selectedKeys.includes(sup.supplier_key);
                  const statusLabel =
                    sup.nudge_status === 'nudged'
                      ? `Reminded on ${formatIndiaDay(sup.last_nudged_at)}`
                      : sup.nudge_status === 'needs_followup'
                        ? `Ask again, last reminded on ${formatIndiaDay(sup.last_nudged_at)}`
                        : 'Not reminded yet';
                  const dotVariant =
                    sup.nudge_status === 'nudged'
                      ? 'success'
                      : sup.nudge_status === 'needs_followup'
                        ? 'warning'
                        : 'error';
                  const invSummary = sup.invoices.map((i) => i.invoice_no).join(', ');
                  return (
                    <ListItem
                      key={sup.supplier_key}
                      startContent={
                        <CheckboxInput
                          label={`Select ${sup.vendor_name}`}
                          isLabelHidden
                          value={isChecked}
                          onChange={(checked) => toggleSupplier(sup.supplier_key, checked)}
                        />
                      }
                      label={`${sup.vendor_name} · ${formatInr(sup.total_stuck_itc)} stuck`}
                      description={`${sup.invoice_count === 1 ? 'Invoice' : `${sup.invoice_count} invoices:`} ${invSummary} · ${statusLabel}`}
                      endContent={
                        <HStack gap={1.5} vAlign="center" wrap="wrap">
                          <StatusDot variant={dotVariant} label={statusLabel} />
                          <Button
                            label="WhatsApp"
                            variant="secondary"
                            size="sm"
                            href={sup.wa_me_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            onClick={() => void logForSuppliers([sup], 'whatsapp')}
                          />
                          <Button
                            label="Email"
                            variant="ghost"
                            size="sm"
                            href={sup.mailto_url}
                            onClick={() => void logForSuppliers([sup], 'email')}
                          />
                        </HStack>
                      }
                    />
                  );
                })}
              </List>
            )}
          </>
        )}

        <HStack hAlign="end">
          <Button label="Close" variant="ghost" onClick={onClose} />
        </HStack>
      </VStack>
    </AppDialog>
  );
}
