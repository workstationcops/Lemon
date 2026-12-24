import {useState} from 'react';
import {Button} from '@astryxdesign/core/Button';
import {Card} from '@astryxdesign/core/Card';
import {Grid} from '@astryxdesign/core/Grid';
import {HStack, VStack} from '@astryxdesign/core/Stack';
import {Table} from '@astryxdesign/core/Table';
import {Heading, Text} from '@astryxdesign/core/Text';
import {dataVars} from '@astryxdesign/core/theme/dataTokens.stylex';
import {formatInr} from '../lib/constants';
import type {MonthlyCashMetricPoint} from '../lib/types';

interface CashDashboardSectionProps {
  activePeriod: string;
  current: MonthlyCashMetricPoint;
  series: MonthlyCashMetricPoint[];
  onSelectPeriod: (returnPeriod: string) => void;
}

function toNum(val: string): number {
  const n = Number(val);
  return Number.isFinite(n) && n > 0 ? n : 0;
}

function formatCompactInr(amount: number): string {
  if (amount >= 10000000) return `₹${(amount / 10000000).toFixed(1)}Cr`;
  if (amount >= 100000) return `₹${(amount / 100000).toFixed(1)}L`;
  if (amount >= 1000) return `₹${Math.round(amount / 1000)}k`;
  return `₹${Math.round(amount)}`;
}

export function CashDashboardSection({
  activePeriod,
  current,
  series,
  onSelectPeriod,
}: CashDashboardSectionProps) {
  const [showTable, setShowTable] = useState(false);

  const metrics = [
    {
      key: 'cash_received_inr' as const,
      label: 'Cash Received',
      subtitle: 'Bank payouts settled this month',
      value: current.cash_received_inr,
      color: dataVars['--color-data-categorical-green'],
    },
    {
      key: 'stuck_cod_inr' as const,
      label: 'Stuck COD',
      subtitle: 'Cash waiting with couriers',
      value: current.stuck_cod_inr,
      color: dataVars['--color-data-categorical-orange'],
    },
    {
      key: 'cash_gst_due_inr' as const,
      label: 'Cash GST Due',
      subtitle: 'Net cash payable on GST return',
      value: current.cash_gst_due_inr,
      color: dataVars['--color-data-categorical-red'],
    },
    {
      key: 'credit_left_inr' as const,
      label: 'Credit Left',
      subtitle: 'ITC carry-forward to next month',
      value: current.credit_left_inr,
      color: dataVars['--color-data-categorical-blue'],
    },
  ];

  const chartSeries = series.slice(-8);
  const rawMax = Math.max(
    0,
    ...chartSeries.flatMap((pt) => [
      toNum(pt.cash_received_inr),
      toNum(pt.stuck_cod_inr),
      toNum(pt.cash_gst_due_inr),
      toNum(pt.credit_left_inr),
    ]),
  );
  const hasAnyNonZero = rawMax > 0;
  const maxVal = Math.max(100, rawMax);

  const svgWidth = 760;
  const svgHeight = 220;
  const padLeft = 58;
  const padRight = 16;
  const padTop = 16;
  const padBottom = 34;
  const plotW = svgWidth - padLeft - padRight;
  const plotH = svgHeight - padTop - padBottom;
  const groupCount = Math.max(1, chartSeries.length);
  const groupW = plotW / groupCount;
  const barW = Math.min(18, Math.max(7, (groupW - 18) / 4));
  const barsSpan = barW * 4 + 9;
  const gridTicks = [0, 0.25, 0.5, 0.75, 1];

  const tableColumns = [
    {
      key: 'period',
      header: 'Month',
      renderCell: (row: MonthlyCashMetricPoint) => (
        <Button
          label={row.period_label}
          variant={row.return_period === activePeriod ? 'primary' : 'ghost'}
          size="sm"
          onClick={() => onSelectPeriod(row.return_period)}
        />
      ),
    },
    {
      key: 'cash_received',
      header: 'Cash Received',
      align: 'end' as const,
      renderCell: (row: MonthlyCashMetricPoint) => (
        <Text hasTabularNumbers>{formatInr(row.cash_received_inr)}</Text>
      ),
    },
    {
      key: 'stuck_cod',
      header: 'Stuck COD',
      align: 'end' as const,
      renderCell: (row: MonthlyCashMetricPoint) => (
        <Text hasTabularNumbers>{formatInr(row.stuck_cod_inr)}</Text>
      ),
    },
    {
      key: 'cash_gst_due',
      header: 'Cash GST Due',
      align: 'end' as const,
      renderCell: (row: MonthlyCashMetricPoint) => (
        <Text hasTabularNumbers>{formatInr(row.cash_gst_due_inr)}</Text>
      ),
    },
    {
      key: 'credit_left',
      header: 'Credit Left',
      align: 'end' as const,
      renderCell: (row: MonthlyCashMetricPoint) => (
        <Text hasTabularNumbers>{formatInr(row.credit_left_inr)}</Text>
      ),
    },
  ];

  return (
    <Card variant="default" padding={4}>
      <VStack gap={4}>
        <HStack hAlign="between" vAlign="center" wrap="wrap" gap={2}>
          <VStack gap={0.5}>
            <Heading level={3}>Cash &amp; GST Pulse — {current.period_label}</Heading>
            <Text type="supporting" color="secondary">
              Track Cash Received vs. Stuck COD vs. Cash GST Due vs. Credit Left across months.
            </Text>
          </VStack>
          <Button
            label={showTable ? 'Hide month table' : 'View month table'}
            variant="ghost"
            size="sm"
            onClick={() => setShowTable((prev) => !prev)}
          />
        </HStack>

        <Grid
          columns={{minWidth: 170, max: 4, repeat: 'fit'}}
          gap={3}
          width="100%"
          align="stretch"
          justify="stretch">
          {metrics.map((m) => (
            <Card key={m.key} variant="muted" padding={3} height="100%">
              <VStack gap={1}>
                <HStack gap={1.5} vAlign="center">
                  <svg width={10} height={10} viewBox="0 0 10 10" aria-hidden="true">
                    <circle cx={5} cy={5} r={5} fill={m.color} />
                  </svg>
                  <Text type="supporting" color="secondary" weight="medium">
                    {m.label}
                  </Text>
                </HStack>
                <Heading level={4} type="display-3">
                  {formatInr(m.value)}
                </Heading>
                <Text type="supporting" color="secondary">
                  {m.subtitle}
                </Text>
              </VStack>
            </Card>
          ))}
        </Grid>

        {chartSeries.length > 0 && !hasAnyNonZero && (
          <Text type="supporting" color="secondary">
            No cash or GST figures recorded across these months yet — upload sales, bank, or
            GSTR-2B files to compare trends over time.
          </Text>
        )}

        {chartSeries.length > 0 && hasAnyNonZero && (
          <VStack gap={2}>
            <svg
              viewBox={`0 0 ${svgWidth} ${svgHeight}`}
              width="100%"
              height={svgHeight}
              role="img"
              aria-label="Multi-month Cash Received, Stuck COD, Cash GST Due, and Credit Left chart">
              {gridTicks.map((ratio) => {
                const y = padTop + plotH * (1 - ratio);
                const tickVal = maxVal * ratio;
                return (
                  <g key={ratio}>
                    <line
                      x1={padLeft}
                      y1={y}
                      x2={svgWidth - padRight}
                      y2={y}
                      stroke={dataVars['--color-data-gray-2']}
                      strokeWidth={1}
                    />
                    <text
                      x={padLeft - 6}
                      y={y + 4}
                      textAnchor="end"
                      fontSize={10}
                      fill="currentColor">
                      {formatCompactInr(tickVal)}
                    </text>
                  </g>
                );
              })}

              {chartSeries.map((pt, idx) => {
                const groupLeft = padLeft + idx * groupW;
                const startX = groupLeft + Math.max(4, (groupW - barsSpan) / 2);
                const isSelected = pt.return_period === activePeriod;
                const vals = [
                  {key: 'cash', label: 'Cash Received', val: toNum(pt.cash_received_inr), raw: pt.cash_received_inr, color: dataVars['--color-data-categorical-green']},
                  {key: 'cod', label: 'Stuck COD', val: toNum(pt.stuck_cod_inr), raw: pt.stuck_cod_inr, color: dataVars['--color-data-categorical-orange']},
                  {key: 'gst', label: 'Cash GST Due', val: toNum(pt.cash_gst_due_inr), raw: pt.cash_gst_due_inr, color: dataVars['--color-data-categorical-red']},
                  {key: 'itc', label: 'Credit Left', val: toNum(pt.credit_left_inr), raw: pt.credit_left_inr, color: dataVars['--color-data-categorical-blue']},
                ];
                return (
                  <g
                    key={pt.return_period}
                    role="button"
                    tabIndex={0}
                    aria-label={`Select ${pt.period_label}: Cash Received ${formatInr(pt.cash_received_inr)}, Stuck COD ${formatInr(pt.stuck_cod_inr)}, Cash GST Due ${formatInr(pt.cash_gst_due_inr)}, Credit Left ${formatInr(pt.credit_left_inr)}`}
                    style={{cursor: 'pointer'}}
                    onClick={() => onSelectPeriod(pt.return_period)}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        onSelectPeriod(pt.return_period);
                      }
                    }}>
                    {isSelected && (
                      <rect
                        x={groupLeft + 2}
                        y={padTop - 2}
                        width={Math.max(20, groupW - 4)}
                        height={plotH + 6}
                        rx={6}
                        fill={dataVars['--color-data-gray-1']}
                      />
                    )}
                    {vals.map((b, bi) => {
                      const rawH = Math.round((b.val / maxVal) * plotH);
                      const barH = b.val > 0 ? Math.max(3, rawH) : 1;
                      const x = startX + bi * (barW + 3);
                      const y = padTop + plotH - barH;
                      return (
                        <rect
                          key={b.key}
                          x={x}
                          y={y}
                          width={barW}
                          height={barH}
                          rx={3}
                          fill={b.color}>
                          <title>{`${pt.period_label} · ${b.label}: ${formatInr(b.raw)}`}</title>
                        </rect>
                      );
                    })}
                    <text
                      x={groupLeft + groupW / 2}
                      y={svgHeight - 10}
                      textAnchor="middle"
                      fontSize={11}
                      fontWeight={isSelected ? '700' : '400'}
                      fill="currentColor">
                      {pt.short_label}
                    </text>
                  </g>
                );
              })}
            </svg>

            <HStack gap={3} wrap="wrap" vAlign="center" hAlign="between">
              <HStack gap={3} wrap="wrap" vAlign="center">
                {metrics.map((m) => (
                  <HStack key={`leg-${m.key}`} gap={1} vAlign="center">
                    <svg width={10} height={10} viewBox="0 0 10 10" aria-hidden="true">
                      <rect width={10} height={10} rx={2} fill={m.color} />
                    </svg>
                    <Text type="supporting" color="secondary">
                      {m.label}
                    </Text>
                  </HStack>
                ))}
              </HStack>
              {chartSeries.length > 1 && (
                <HStack gap={1} wrap="wrap">
                  {chartSeries.map((pt) => (
                    <Button
                      key={`pick-${pt.return_period}`}
                      label={pt.short_label}
                      variant={pt.return_period === activePeriod ? 'primary' : 'ghost'}
                      size="sm"
                      onClick={() => onSelectPeriod(pt.return_period)}
                    />
                  ))}
                </HStack>
              )}
            </HStack>
          </VStack>
        )}

        {showTable && chartSeries.length > 0 && (
          <Table
            data={chartSeries}
            columns={tableColumns}
            idKey="return_period"
            density="compact"
            hasHover
          />
        )}
      </VStack>
    </Card>
  );
}
