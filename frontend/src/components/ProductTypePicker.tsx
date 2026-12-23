import {useEffect, useRef, useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {List, ListItem} from '@astryxdesign/core/List';
import {HStack, StackItem, VStack} from '@astryxdesign/core/Stack';
import {Text} from '@astryxdesign/core/Text';
import {TextInput} from '@astryxdesign/core/TextInput';
import {apiGet} from '../lib/api';
import {getTodayIsoDate} from '../lib/constants';
import {pctText} from '../features/helpers/shared';

/** A product with a GST rate Lemon knows: a catalogue entry, or one of the founder's own codes. */
export interface ProductChoice {
  hsnCode: string;
  sku?: string;
  description: string;
  rateLabel: string;
}

interface RateRow {
  rate_rule: string;
  flat_rate: string;
  low_rate: string;
  high_rate: string;
}

interface CatalogEntry extends RateRow {
  code: string;
  description: string;
}

interface OwnCode {
  sku: string;
  hsn_code: string;
  description?: string;
  custom_gst_rate?: string | null;
  effective_from?: string | null;
  effective_to?: string | null;
  rate_is_valid: boolean;
  catalog_rate: RateRow | null;
}

interface ProductTypePickerProps {
  label: string;
  value: ProductChoice | null;
  onChange: (value: ProductChoice | null) => void;
}

const MAX_ROWS = 6;
const SEARCH_DELAY_MS = 400;

function rateText(rate: RateRow): string {
  return rate.rate_rule.startsWith('value_threshold')
    ? `${pctText(rate.low_rate)} / ${pctText(rate.high_rate)}`
    : pctText(rate.flat_rate);
}

function isActiveToday(code: OwnCode): boolean {
  const today = getTodayIsoDate();
  return (
    (!code.effective_from || code.effective_from <= today) &&
    (!code.effective_to || code.effective_to >= today)
  );
}

export function ProductTypePicker({label, value, onChange}: ProductTypePickerProps) {
  const [query, setQuery] = useState('');
  const [rows, setRows] = useState<ProductChoice[] | null>(null);
  const [notes, setNotes] = useState<string[]>([]);
  const [isSearching, setIsSearching] = useState(false);
  const [error, setError] = useState('');
  const requestRef = useRef(0);
  const timerRef = useRef<number | undefined>(undefined);

  function cancelSearch() {
    window.clearTimeout(timerRef.current);
    requestRef.current += 1;
    setIsSearching(false);
  }

  useEffect(
    () => () => {
      window.clearTimeout(timerRef.current);
      requestRef.current += 1;
    },
    [],
  );

  async function search(text: string) {
    cancelSearch();
    const q = text.trim();
    if (!q) {
      setRows(null);
      return;
    }
    const request = requestRef.current;
    setIsSearching(true);
    const [own, catalog] = await Promise.all([
      apiGet<{overrides?: OwnCode[]}>(`/api/v1/hsn/overrides?q=${encodeURIComponent(q)}`),
      apiGet<{entries?: CatalogEntry[]}>(`/api/v1/hsn/catalog?q=${encodeURIComponent(q)}`),
    ]);
    // An answer for an older search text is ignored.
    if (request !== requestRef.current) {
      return;
    }
    setIsSearching(false);
    setError(own.ok && catalog.ok ? '' : 'Lemon could not search just now. Try again.');

    const found: ProductChoice[] = [];
    const problems: string[] = [];
    for (const code of own.data.overrides || []) {
      if (!isActiveToday(code)) {
        continue;
      }
      if (!code.rate_is_valid) {
        problems.push(
          `The GST rate saved for ${code.sku} is ${pctText(code.custom_gst_rate || '0')}, which is not a GST rate. Correct it under Product tax codes.`,
        );
        continue;
      }
      const rateLabel = code.custom_gst_rate
        ? pctText(code.custom_gst_rate)
        : code.catalog_rate
          ? rateText(code.catalog_rate)
          : '';
      if (rateLabel) {
        found.push({
          hsnCode: code.hsn_code,
          sku: code.sku,
          description: code.description || code.sku,
          rateLabel,
        });
      }
    }
    for (const entry of catalog.data.entries || []) {
      found.push({hsnCode: entry.code, description: entry.description, rateLabel: rateText(entry)});
    }
    setRows(found.slice(0, MAX_ROWS));
    setNotes(problems);
  }

  function handleType(text: string) {
    setQuery(text);
    cancelSearch();
    if (!text.trim()) {
      setRows(null);
      setNotes([]);
      setError('');
      return;
    }
    timerRef.current = window.setTimeout(() => void search(text), SEARCH_DELAY_MS);
  }

  function choose(choice: ProductChoice | null) {
    cancelSearch();
    setQuery('');
    setRows(null);
    setNotes([]);
    setError('');
    onChange(choice);
  }

  if (value) {
    return (
      <VStack gap={1}>
        <Text type="supporting" color="secondary">
          {label}
        </Text>
        <HStack gap={2} vAlign="center" wrap="wrap">
          <Text weight="semibold">{value.description}</Text>
          <Text color="secondary">GST {value.rateLabel}</Text>
          <Button label="Change" variant="ghost" size="sm" onClick={() => choose(null)} />
        </HStack>
      </VStack>
    );
  }

  return (
    <VStack gap={2}>
      <HStack gap={2} vAlign="end" wrap="wrap">
        <StackItem size="fill">
          <TextInput
            label={label}
            placeholder="Type what you sell, e.g. face serum"
            value={query}
            width="100%"
            onChange={handleType}
            onEnter={() => void search(query)}
          />
        </StackItem>
        <Button label="Search" isLoading={isSearching} onClick={() => void search(query)} />
      </HStack>
      {rows && rows.length > 0 && (
        <List density="compact" hasDividers>
          {rows.map((row) => (
            <ListItem
              key={`${row.sku || ''}-${row.hsnCode}`}
              label={<Text>{row.description}</Text>}
              description={row.sku ? `Your code ${row.sku}` : undefined}
              endContent={<Text weight="medium">{row.rateLabel}</Text>}
              onClick={() => choose(row)}
            />
          ))}
        </List>
      )}
      {notes.map((note) => (
        <Text key={note}>{note}</Text>
      ))}
      {error && <Text role="alert">{error}</Text>}
      {rows && rows.length === 0 && !error && !isSearching && notes.length === 0 && (
        <Text role="status">
          Lemon does not know this product. Save its tax code and GST rate under Product tax codes,
          then pick it here.
        </Text>
      )}
    </VStack>
  );
}
