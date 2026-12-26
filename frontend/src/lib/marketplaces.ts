import type {MarketplaceRunRecord} from './types';

const CHANNEL_LABELS: Record<string, string> = {
  amazon_in: 'Amazon',
  flipkart: 'Flipkart',
  blinkit_b2b_po: 'Blinkit',
  zepto_b2b_po: 'Zepto',
  meesho: 'Meesho',
  nykaa: 'Nykaa',
};

export function channelLabel(channel: string): string {
  return CHANNEL_LABELS[channel] || channel.replace(/_/g, ' ');
}

/** The server lists every upload, newest first. Keep one row per channel and month. */
export function latestRuns(runs: MarketplaceRunRecord[]): MarketplaceRunRecord[] {
  const seen = new Set<string>();
  return runs.filter((run) => {
    const key = `${run.channel}:${run.return_period}`;
    if (seen.has(key)) {
      return false;
    }
    seen.add(key);
    return true;
  });
}
