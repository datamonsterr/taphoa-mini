import { useAuth } from '@clerk/expo';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';

import { keys } from '../keys';
import {
  createInvite,
  setPin,
  getMe,
  getStore,
  listMembers,
  patchStore,
  removeMember,
  updateMember,
} from '../store';
import type { StorePatch } from '../types';
import { invalidate } from './shared';

export function useMe(enabled = true) {
  const { userId, isSignedIn } = useAuth();
  return useQuery({
    queryKey: keys.me(userId),
    queryFn: getMe,
    enabled: enabled && !!isSignedIn,
    staleTime: 0,
    retry: false,
    retryOnMount: false,
  });
}

/**
 * `live` asks the server on every mount (the pay QR and the account screen must show the bank
 * account another phone may just have changed); otherwise the default freshness window applies.
 */
export const useStore = (options?: { live?: boolean }) =>
  useQuery({
    queryKey: keys.store(),
    queryFn: getStore,
    refetchOnMount: options?.live ? 'always' : true,
  });

export const useMembers = () =>
  useQuery({ queryKey: keys.members(), queryFn: listMembers });

export function usePatchStore() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (patch: StorePatch) => patchStore(patch),
    onSuccess: () =>
      invalidate(
        qc,
        keys.store(),
        keys.me(),
        keys.alerts.all(),
        keys.stock.all(),
        keys.products.all(),
      ),
  });
}

export function useSetPin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (pin: string | null) => setPin(pin),
    onSuccess: () => invalidate(qc, keys.members(), keys.me()),
  });
}

/** A role change also changes what that member may do; `me` carries the caller's own role. */
export function useUpdateMember() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (input: { id: string; role: 'lead' | 'seller' }) =>
      updateMember(input.id, { role: input.role }),
    onSuccess: () => invalidate(qc, keys.members(), keys.me()),
  });
}

export function useRemoveMember() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => removeMember(id),
    onSuccess: () => invalidate(qc, keys.members(), keys.me()),
  });
}

export function useCreateInvite() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: createInvite,
    onSuccess: () => invalidate(qc, keys.members()),
  });
}
