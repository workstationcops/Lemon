import type {MarketplaceRunRecord} from './types';

export function channelLabel(channel: string): string {
  if (channel === 'amazon_in') {
    return 'Amazon';
  }
  return channel === 'flipkart' ? 'Flipkart' : channel.replace(/_/g, ' ');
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
