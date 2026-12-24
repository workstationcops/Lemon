import {DropdownMenu} from '@astryxdesign/core/DropdownMenu';
import type {HelperId} from '../../lib/types';

/** Tools for a job that comes up now and then. The others live where they are used. */
const MORE_TOOLS: Array<{id: HelperId; title: string; summary: string}> = [
  {
    id: 'price_check',
    title: 'Check a price or discount',
    summary: 'The GST on a price, a discount or a gift box.',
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
    id: 'portal_copilot',
    title: 'Help me on a government website',
    summary: 'Guided steps on the GST, Udyam or trademark site.',
  },
];

export function MoreTools({onOpenHelper}: {onOpenHelper: (helper: HelperId) => void}) {
  return (
    <DropdownMenu
      button={{label: 'More tools', variant: 'ghost', size: 'sm'}}
      alignment="end"
      menuWidth={320}
      items={MORE_TOOLS.map((tool) => ({
        label: tool.title,
        description: tool.summary,
        onClick: () => onOpenHelper(tool.id),
      }))}
    />
  );
}
