import {useEffect, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {List, ListItem} from '@astryxdesign/core/List';
import {VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {useToast} from '@astryxdesign/core/Toast';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {apiGet, apiPost, downloadCompleteCAAuditPack} from '../../lib/api';
import {
  formatDay,
  formatInr,
  getCurrentReturnPeriod,
  getTodayIsoDate,
  isCorporateEntity,
  plainText,
} from '../../lib/constants';
import type {BrandProfile} from '../../lib/types';

interface Deadline {
  deadline_id: string;
  title: string;
  due_date: string;
  days_remaining: number;
}

interface OverviewResult {
  calendar?: {deadlines?: Deadline[]};
}

interface RocResult {
  annual_return_form?: string;
  total_accrued_late_fee_inr?: string;
  plain_english_summary?: string;
}

interface DeadlinesHelperProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  defaultAuditPeriod?: string;
}

const DATES_SHOWN = 5;
const WHAT_LEMON_DOES =
  'Lemon lists the dates and packs the papers for your CA. It does not file with the company register.';

export function DeadlinesHelper({
  profile,
  isSampleMode,
  defaultAuditPeriod,
}: DeadlinesHelperProps) {
  const showToast = useToast();
  const [dates, setDates] = useState<Deadline[] | null>(null);
  const [roc, setRoc] = useState<RocResult | null>(null);
  const [error, setError] = useState('');
  const [isDownloading, setIsDownloading] = useState(false);

  useEffect(() => {
    let isOpen = true;

    async function load() {
      const turnover = profile.prior_fy_turnover_inr || '0.00';
      const base = {
        brand_name: profile.brand_name,
        entity_type: profile.entity_type,
        brand_state: profile.brand_state,
        brand_gstin: profile.brand_gstin,
        prior_fy_turnover_inr: turnover,
        use_workspace_books: true,
        horizon_days: 365,
        // The sample profile carries its own date; "next" means from today.
        as_of_date: getTodayIsoDate(),
      };
      let request: Record<string, unknown> = {
        ...base,
        aato_inr: turnover,
        gst_registered: Boolean(profile.brand_gstin.trim()),
        exports_goods: false,
        export_turnover_inr: '0.00',
        uses_foreign_saas_usd: false,
        runs_meta_india_ads: false,
        buys_from_micro_small_vendors: false,
        plans_trademark_filing: false,
      };
      if (isSampleMode) {
        const sample = await apiGet<{default_profile?: Record<string, unknown>}>(
          '/api/v1/compliance/sample-profile',
        );
        request = {...(sample.data.default_profile || {}), ...base};
      }
      const overview = await apiPost<OverviewResult>('/api/v1/compliance/overview', request);
      if (!isOpen) {
        return;
      }
      const deadlines = overview.data.calendar?.deadlines;
      if (!deadlines) {
        setError('Lemon could not list your dates just now. Try again.');
        return;
      }
      setDates(
        deadlines
          .filter((item) => item.days_remaining >= 0)
          .sort((a, b) => a.due_date.localeCompare(b.due_date))
          .slice(0, DATES_SHOWN),
      );

      // Company filings need the founder's AGM records, so only the sample brand shows them.
      if (isSampleMode && isCorporateEntity(profile.entity_type)) {
        const bundle = await apiGet<{presets?: Record<string, Record<string, unknown>>}>(
          '/api/v1/roc/sample-bundle',
        );
        const evaluated = await apiPost<RocResult>('/api/v1/roc/evaluate', {
          ...(bundle.data.presets?.pvt_ltd_clean_all_filed || {}),
          brand_name: profile.brand_name,
          entity_type: profile.entity_type,
          persist_audit: false,
        });
        if (isOpen) {
          setRoc(evaluated.data);
        }
      }
    }

    void load();
    return () => {
      isOpen = false;
    };
  }, [profile, isSampleMode]);

  async function downloadPack() {
    const period = defaultAuditPeriod || getCurrentReturnPeriod();
    setIsDownloading(true);
    const res = await downloadCompleteCAAuditPack(period, profile.brand_id || undefined);
    setIsDownloading(false);
    if (!res.ok) {
      showToast({
        body: res.error || 'Could not build the Complete CA Audit Pack ZIP.',
        type: 'error',
        uniqueID: 'helper-audit-pack-err',
      });
      return;
    }
    showToast({
      body: `Downloaded ${res.filename} (${res.filesCount} files, SHA-256 ${res.sha256.slice(0, 12)}...).`,
      type: 'info',
      uniqueID: 'helper-audit-pack-ok',
    });
  }

  return (
    <VStack gap={3}>
      <Text color="secondary">{WHAT_LEMON_DOES}</Text>
      {!dates && !error && <Text color="secondary">Looking up your dates…</Text>}
      {error && <Text role="alert">{error}</Text>}
      {dates && dates.length === 0 && (
        <Text>Lemon has no due dates for you in the next 12 months.</Text>
      )}
      {dates && dates.length > 0 && (
        <List density="compact" hasDividers header="Your next due dates">
          {dates.map((item) => (
            <ListItem
              key={item.deadline_id}
              label={<Text>{item.title}</Text>}
              description={formatDay(item.due_date)}
            />
          ))}
        </List>
      )}
      {roc && (
        <VStack gap={1}>
          <Text>
            Sample company filings: late fee so far{' '}
            {formatInr(roc.total_accrued_late_fee_inr)}.
          </Text>
          <CADetailsDisclosure
            details={`${plainText(roc.plain_english_summary || '')} Annual return form: ${roc.annual_return_form || 'not set'}.`}
          />
        </VStack>
      )}
      <Button
        label="Download Complete CA Audit Pack (.zip)"
        variant="primary"
        isLoading={isDownloading}
        onClick={() => void downloadPack()}
      />
    </VStack>
  );
}
