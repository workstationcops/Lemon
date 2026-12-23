import {Suspense, lazy, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Divider} from '@astryxdesign/core/Divider';
import {VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {CADetailsDisclosure} from '../../components/CADetailsDisclosure';
import {RouteLoader} from '../../components/RouteLoader';
import {apiGet, apiPost} from '../../lib/api';
import {formatInr, plainText} from '../../lib/constants';
import type {BrandProfile} from '../../lib/types';

const HSNOverridesSection = lazy(() =>
  import('../setup/HSNOverridesSection').then((m) => ({default: m.HSNOverridesSection})),
);

interface ProductCodesHelperProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  onOpenMarketplaces: () => void;
}

export function ProductCodesHelper({
  profile,
  isSampleMode,
  onOpenMarketplaces,
}: ProductCodesHelperProps) {
  const [summary, setSummary] = useState('');
  const [caDetails, setCaDetails] = useState('');
  const [isBusy, setIsBusy] = useState(false);

  async function previewSample() {
    setIsBusy(true);
    const sample = await apiGet<{multichannel_default?: Record<string, unknown>}>(
      '/api/v1/multichannel/sample-bundle',
    );
    const res = await apiPost<Record<string, unknown>>('/api/v1/multichannel/reconcile', {
      ...(sample.data.multichannel_default || {}),
      brand_name: profile.brand_name,
      persist_audit: false,
    });
    setIsBusy(false);
    setSummary(plainText(String(res.data.plain_english_summary || 'Sample check finished.')));
    setCaDetails(
      `Net sales: ${formatInr(String(res.data.net_sales_revenue_inr || '0'))} | ` +
        `Marketplace TCS (0.5%): ${formatInr(String(res.data.total_statutory_tcs_inr || '0'))} | ` +
        `Stock transfer value: ${formatInr(String(res.data.stock_transfer_value_inr || '0'))}`,
    );
  }

  return (
    <VStack gap={4}>
      <Suspense fallback={<RouteLoader label="Loading your product codes…" />}>
        <HSNOverridesSection />
      </Suspense>
      <Divider />
      {isSampleMode && (
        <VStack gap={2}>
          <Text color="secondary">The sample brand also sells on marketplaces.</Text>
          <Button
            label="Preview the sample marketplace check"
            variant="secondary"
            isLoading={isBusy}
            onClick={() => void previewSample()}
          />
          {summary && (
            <Card padding={4} variant="muted">
              <VStack gap={2}>
                <Text>{summary}</Text>
                <CADetailsDisclosure details={caDetails} />
              </VStack>
            </Card>
          )}
        </VStack>
      )}
      <Button
        label="Set up marketplaces and banks"
        variant="secondary"
        onClick={onOpenMarketplaces}
      />
    </VStack>
  );
}
