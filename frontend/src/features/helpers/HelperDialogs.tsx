import {Suspense, lazy, useState, type ReactNode} from 'react';
import {AppDialog} from '../../components/AppDialog';
import {RouteLoader} from '../../components/RouteLoader';
import {AdsSoftwareHelper} from './AdsSoftwareHelper';
import {InvoiceHelper} from './InvoiceHelper';
import {LaunchHelper} from './LaunchHelper';
import {PriceHelper} from './PriceHelper';
import {ProductCodesHelper} from './ProductCodesHelper';
import {SETUP_ANCHOR_KEY, type BrandProfile, type HelperId, type SetupSection} from '../../lib/types';

const BrowserCopilotPanel = lazy(() =>
  import('../../components/BrowserCopilotPanel').then((m) => ({
    default: m.BrowserCopilotPanel,
  })),
);

const ShopifyConnectSection = lazy(() =>
  import('../setup/ShopifyConnectSection').then((m) => ({
    default: m.ShopifyConnectSection,
  })),
);

interface HelperDialogsProps {
  profile: BrandProfile;
  isSampleMode: boolean;
  returnPeriod: string;
  openHelper: HelperId | null;
  onClose: () => void;
  onOpenSetup: (section: SetupSection) => void;
  onMutated: () => Promise<void>;
}

/** The small tools. Each one opens over the page the founder is on. */
export function HelperDialogs({
  profile,
  isSampleMode,
  returnPeriod,
  openHelper,
  onClose,
  onOpenSetup,
  onMutated,
}: HelperDialogsProps) {
  // A helper is built when first opened and kept, so closing it does not lose what was typed.
  const [visited, setVisited] = useState<HelperId[]>([]);
  if (openHelper && !visited.includes(openHelper)) {
    setVisited([...visited, openHelper]);
  }
  // Another brand starts with empty helpers.
  const brandKey = `${profile.brand_id || 'default'}-${isSampleMode}`;

  function openSetup(section: SetupSection) {
    onClose();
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
      onClose={onClose}
      width={width}>
      {visited.includes(id) && content}
    </AppDialog>
  );

  return (
    <>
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
        'portal_copilot',
        'Government website guide',
        580,
        <Suspense fallback={<RouteLoader label="Loading the guide…" />}>
          <BrowserCopilotPanel
            key={brandKey}
            profile={profile}
            returnPeriod={returnPeriod}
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
    </>
  );
}
