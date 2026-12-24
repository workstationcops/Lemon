import {Suspense, lazy, useState, type ReactNode} from 'react';
import {Icon} from '@astryxdesign/core/Icon';
import {List, ListItem} from '@astryxdesign/core/List';
import {VStack} from '@astryxdesign/core/Stack';
import {Heading, Text} from '@astryxdesign/core/Text';
import {ChevronRightIcon} from '@heroicons/react/24/outline';
import {AppDialog} from '../components/AppDialog';
import {RouteLoader} from '../components/RouteLoader';
import {AdsSoftwareHelper} from '../features/helpers/AdsSoftwareHelper';
import {DeadlinesHelper} from '../features/helpers/DeadlinesHelper';
import {InvoiceHelper} from '../features/helpers/InvoiceHelper';
import {LaunchHelper} from '../features/helpers/LaunchHelper';
import {PriceHelper} from '../features/helpers/PriceHelper';
import {ProductCodesHelper} from '../features/helpers/ProductCodesHelper';
import {SETUP_ANCHOR_KEY, type BrandProfile, type HelperId, type SetupSection} from '../lib/types';

const BrowserCopilotPanel = lazy(() =>
  import('../components/BrowserCopilotPanel').then((m) => ({
    default: m.BrowserCopilotPanel,
  })),
);

const ShopifyConnectSection = lazy(() =>
  import('../features/setup/ShopifyConnectSection').then((m) => ({
    default: m.ShopifyConnectSection,
  })),
);

interface HelpersTabProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  defaultAuditPeriod?: string;
  openHelper: HelperId | null;
  onSelectHelper: (helper: HelperId | null) => void;
  onOpenSetup: (section: SetupSection) => void;
  onMutated: () => Promise<void>;
}

const HELPER_ROWS: Array<{id: HelperId; title: string; summary: string}> = [
  {
    id: 'price_check',
    title: 'Check a price or discount',
    summary: 'See the GST on a price, a discount or a gift box.',
  },
  {
    id: 'invoice',
    title: 'Create a GST invoice',
    summary: 'Make an invoice for a customer and print it.',
  },
  {
    id: 'ads_software',
    title: 'Ads and foreign software tax',
    summary: 'The tax on your Meta ads and dollar software bills.',
  },
  {
    id: 'launch',
    title: 'Start a new brand',
    summary: 'Free Udyam registration, GST papers and a brand name check.',
  },
  {
    id: 'schemes_roc',
    title: 'Yearly deadlines and CA pack',
    summary: 'Your next due dates and one ZIP of papers for your CA.',
  },
  {
    id: 'portal_copilot',
    title: 'Help me on a government website',
    summary: 'Guided steps on GST, Udyam, or Trademark sites while you stay in full control.',
  },
  {
    id: 'scale',
    title: 'Product tax codes',
    summary: 'Save the tax code and GST rate of your own products.',
  },
  {
    id: 'shopify_check',
    title: 'Check the tax on your Shopify products',
    summary: 'Find products in your store with a wrong or missing GST rate.',
  },
];

export function HelpersTab({
  profile,
  isSampleMode,
  defaultAuditPeriod,
  openHelper,
  onSelectHelper,
  onOpenSetup,
  onMutated,
}: HelpersTabProps) {
  // A helper is built when first opened and kept, so closing it does not lose what was typed.
  const [visited, setVisited] = useState<HelperId[]>([]);
  if (openHelper && !visited.includes(openHelper)) {
    setVisited([...visited, openHelper]);
  }
  // Another brand starts with empty helpers.
  const brandKey = `${profile.brand_id || 'default'}-${isSampleMode}`;

  function openSetup(section: SetupSection) {
    onSelectHelper(null);
    onOpenSetup(section);
  }

  function openMarketplaces() {
    window.sessionStorage.setItem(SETUP_ANCHOR_KEY, 'marketplaces');
    openSetup('uploads');
  }

  const dialog = (id: HelperId, title: string, width: number, content: ReactNode) => (
    <AppDialog
      title={title}
      isOpen={openHelper === id}
      onClose={() => onSelectHelper(null)}
      width={width}>
      {visited.includes(id) && content}
    </AppDialog>
  );

  return (
    <VStack gap={4} maxWidth={800}>
      <VStack gap={1}>
        <Heading level={2}>Helpers</Heading>
        <Text color="secondary">
          Small tools for one job each. Open one when you need it.
        </Text>
      </VStack>

      <List density="spacious" hasDividers edge="outset">
        {HELPER_ROWS.map((row) => (
          <ListItem
            key={row.id}
            label={row.title}
            description={
              <Text type="supporting" color="secondary">
                {row.summary}
              </Text>
            }
            onClick={() => onSelectHelper(row.id)}
            endContent={<Icon icon={ChevronRightIcon} size="sm" color="secondary" />}
          />
        ))}
      </List>

      {dialog(
        'price_check',
        'Check a price or discount',
        560,
        <PriceHelper key={brandKey} profile={profile} />,
      )}
      {dialog(
        'invoice',
        'Create a GST invoice',
        760,
        <InvoiceHelper
          key={brandKey}
          profile={profile}
          isSampleMode={isSampleMode}
          onOpenSetup={() => openSetup('business')}
        />,
      )}
      {dialog(
        'ads_software',
        'Ads and foreign software tax',
        540,
        <AdsSoftwareHelper key={brandKey} profile={profile} isSampleMode={isSampleMode} />,
      )}
      {dialog('launch', 'Start a new brand', 640, <LaunchHelper key={brandKey} profile={profile} />)}
      {dialog(
        'schemes_roc',
        'Yearly deadlines and CA pack',
        620,
        <DeadlinesHelper
          key={brandKey}
          profile={profile}
          isSampleMode={isSampleMode}
          defaultAuditPeriod={defaultAuditPeriod}
        />,
      )}

      {dialog(
        'portal_copilot',
        'Government website guide',
        580,
        <Suspense fallback={<RouteLoader label="Loading the guide…" />}>
          <BrowserCopilotPanel
            key={brandKey}
            profile={profile}
            returnPeriod={defaultAuditPeriod}
          />
        </Suspense>,
      )}

      {dialog(
        'scale',
        'Product tax codes',
        580,
        <ProductCodesHelper
          key={brandKey}
          profile={profile}
          isSampleMode={isSampleMode}
          onOpenMarketplaces={openMarketplaces}
        />,
      )}

      {dialog(
        'shopify_check',
        'Check the tax on your Shopify products',
        680,
        <Suspense fallback={<RouteLoader label="Loading the check…" />}>
          <ShopifyConnectSection
            key={brandKey}
            profile={profile}
            isSampleMode={isSampleMode}
            onSynced={onMutated}
          />
        </Suspense>,
      )}
    </VStack>
  );
}
