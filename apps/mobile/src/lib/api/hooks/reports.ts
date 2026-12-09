import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { addDays, businessDate, startOfWeek, subMonths } from '@/lib/date';

import { getDigest } from '../digest';
import { isApiError } from '../errors';
import { keys } from '../keys';
import {
  acceptAlert,
  createDayClose,
  dismissAlert,
  getDayClose,
  getReportSummary,
  getTodayReport,
  getTopProducts,
  listAlerts,
} from '../ledger';
import { fillSummaryBuckets } from '../summary';
import type { AlertStatus, ReportPeriod } from '../types';
import { invalidate, REPORT_STALE_TIME_MS } from './shared';

export const useAlerts = (status: AlertStatus = 'open', enabled = true) =>
  useQuery({
    queryKey: keys.alerts.list(status),
    queryFn: () => listAlerts(status),
    enabled,
  });

export const useTodayReport = (date?: string) =>
  useQuery({
    queryKey: keys.reports.today(date),
    // Cash and sales can come from another phone or the outbox, which invalidate nothing here:
    // the figures (and the Chốt sổ expected cash) are read again on every mount.
    refetchOnMount: 'always',
    queryFn: () => getTodayReport(date),
  });

/** Date range and bucket size behind the day / week / month bars of the report screen. */
export function summaryRange(period: ReportPeriod, now: Date = new Date()) {
  const today = businessDate(now);
  switch (period) {
    case 'day':
      return {
        from: addDays(today, -6),
        to: today,
        granularity: 'day' as const,
      };
    case 'week':
      return {
        from: startOfWeek(addDays(today, -35)),
        to: today,
        granularity: 'week' as const,
      };
    case 'month':
      return {
        from: subMonths(today, 5),
        to: today,
        granularity: 'month' as const,
      };
  }
}

/** `date` (YYYY-MM-DD) is part of the key, so the ranges move on at midnight. */
export const useReportSummary = (
  period: ReportPeriod,
  date: string = businessDate(),
) =>
  useQuery({
    queryKey: keys.reports.summary(period, date),
    staleTime: REPORT_STALE_TIME_MS,
    queryFn: () => getReportSummary(summaryRange(period, new Date(date))),
    // The server lists only buckets with activity; the chart needs every day/week/month.
    select: (report) =>
      fillSummaryBuckets(report, summaryRange(period, new Date(date))),
  });

/** Best sellers of a date range; sales invalidate `reports.all()`, so it follows them. */
export const useTopProducts = (
  range: { from: string; to: string },
  limit = 5,
) =>
  useQuery({
    queryKey: keys.reports.top(range.from, range.to, limit),
    queryFn: () => getTopProducts({ ...range, sort: 'revenue', limit }),
  });

/** Day close of a business date; `null` when the day is not closed yet (404). */
export const useDayClose = (date: string) =>
  useQuery({
    queryKey: keys.reports.dayClose(date),
    // A close made on another phone decides whether this one may close again (#202).
    refetchOnMount: 'always',
    queryFn: async () => {
      try {
        return await getDayClose(date);
      } catch (error) {
        if (isApiError(error) && error.status === 404) return null;
        throw error;
      }
    },
  });

export const useDigest = (businessDate?: string) =>
  useQuery({
    queryKey: keys.digest(businessDate),
    queryFn: async () => {
      try {
        return await getDigest(businessDate);
      } catch (error) {
        if (isApiError(error) && error.status === 404) return null;
        throw error;
      }
    },
    staleTime: 5 * 60_000,
    retry: false,
  });

/**
 * The digest screen's read: marks the digest read for the caller, then refreshes the dashboard
 * card (a separate query) so its "Mới" badge goes away only after the digest was opened.
 */
export const useOpenDigest = (businessDate?: string) => {
  const client = useQueryClient();
  return useQuery({
    queryKey: keys.digestOpen(businessDate),
    queryFn: async () => {
      try {
        const digest = await getDigest(businessDate, true);
        void client.invalidateQueries({ queryKey: [...keys.all, 'digest'] });
        return digest;
      } catch (error) {
        if (isApiError(error) && error.status === 404) return null;
        throw error;
      }
    },
    staleTime: 5 * 60_000,
    retry: false,
  });
};

export function useAcceptAlert() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; new_price?: number }) =>
      acceptAlert(input.id, input.new_price),
    onSuccess: () => invalidate(qc, keys.alerts.all(), keys.products.all()),
  });
}

export function useDismissAlert() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: dismissAlert,
    onSuccess: () => invalidate(qc, keys.alerts.all()),
  });
}

export function useCreateDayClose() {
  const qc = useQueryClient();
  return useMutation({
    // A close records the count taken now: offline it must fail, never wait and send later.
    networkMode: 'always',
    mutationFn: (input: {
      date: string;
      counted_cash: number;
      opening_float?: number;
      note?: string;
    }) =>
      createDayClose(input.date, {
        counted_cash: input.counted_cash,
        opening_float: input.opening_float,
        note: input.note,
      }),
    onSuccess: () => invalidate(qc, keys.reports.all()),
  });
}
