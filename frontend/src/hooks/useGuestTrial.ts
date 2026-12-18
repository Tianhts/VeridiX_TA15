import { useCallback, useEffect, useRef, useState } from "react";
import { apiClient, getApiConnectionMessage } from "@/lib/apiClient";
import { isUsableTrialResponse, type DetectionResult } from "@/types/detector";

const TRIAL_LIMIT = 3;
const emptyTrial = {
    remaining: null as number | null,
    result: null as DetectionResult | null,
    loading: false,
    quotaError: false,
    error: null as string | null,
};

type TrialScope = {
    revision: number;
    controller: AbortController;
    busy: boolean;
    retry?: { text: string; id: string };
};

function readRemaining(value: unknown): number | null {
    const quota = value as { limit?: unknown; remaining?: unknown } | null;
    const remaining = quota?.remaining;
    return quota?.limit === TRIAL_LIMIT && typeof remaining === "number" &&
        Number.isInteger(remaining) && remaining >= 0 && remaining <= TRIAL_LIMIT ? remaining : null;
}

let openingSession: Promise<number | null> | undefined;

function openSession() {
    const request = async () => {
        const { data } = await apiClient.post<unknown>("/api/v1/trial/session", null, { withCredentials: true });
        return readRemaining(data);
    };
    // Use one cookie bootstrap across mounts, and across tabs when Web Locks is available.
    const locks = typeof navigator === "undefined" ? undefined : navigator.locks;
    const requestWithLock = async () => locks ? await locks.request("veridix-guest-session", request) : request();
    openingSession ??= requestWithLock()
        .finally(() => { openingSession = undefined; });
    return openingSession;
}

function trialRequestId() {
    if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
    // getRandomValues is also available to a browser using a local HTTP address.
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function useGuestTrial(revision: number | null) {
    const active = useRef<TrialScope | null>(null);
    const [state, setState] = useState({ revision, ...emptyTrial });
    const view = state.revision === revision ? state : emptyTrial;

    const update = useCallback((scope: TrialScope, patch: Partial<typeof emptyTrial>) => {
        if (active.current !== scope || scope.controller.signal.aborted) return;
        setState(previous => ({ ...emptyTrial, ...(previous.revision === scope.revision ? previous : {}),
            ...patch, revision: scope.revision }));
    }, []);

    const loadQuota = useCallback(async (scope: TrialScope) => {
        if (scope.busy) return;
        scope.busy = true;
        update(scope, { quotaError: false });
        const remaining = await openSession().catch(() => null);
        scope.busy = false;
        update(scope, { remaining, quotaError: remaining === null });
    }, [update]);

    useEffect(() => {
        if (revision === null) return;
        const scope = { revision, controller: new AbortController(), busy: false };
        active.current = scope;
        void loadQuota(scope);
        return () => scope.controller.abort();
    }, [revision, loadQuota]);

    const analyze = async (text: string) => {
        const scope = active.current;
        if (!scope || scope.revision !== revision || scope.busy || scope.controller.signal.aborted ||
            view.remaining === null || view.remaining === 0) return;
        scope.busy = true;
        update(scope, { loading: true, error: null });
        try {
            if (scope.retry?.text !== text) scope.retry = { text, id: trialRequestId() };
            const { data } = await apiClient.post<{ quota?: unknown }>("/api/v1/trial/text", {
                request_id: scope.retry.id, text,
            }, { withCredentials: true, signal: scope.controller.signal, timeout: 180000 });
            const remaining = readRemaining(data?.quota);
            if (remaining === null || !isUsableTrialResponse(data)) {
                update(scope, { error: "Respons analisis tamu tidak valid. Silakan coba lagi." });
                return;
            }
            scope.retry = undefined;
            update(scope, { remaining, result: data });
        } catch (error: unknown) {
            const response = (error as { response?: { status?: number; data?: { detail?: unknown } } } | null)?.response;
            const detail = response?.data?.detail as string | { code?: unknown; message?: unknown; quota?: unknown } | null;
            const code = typeof detail === "object" ? detail?.code : undefined;
            const message = typeof detail === "string" ? detail : detail?.message;
            const needsSession = code === "GUEST_TRIAL_SESSION_REQUIRED";
            if (code === "GUEST_TRIAL_FAILED" || code === "GUEST_TRIAL_BUSY" ||
                ((response?.status ?? 500) < 500 && !needsSession && code !== "GUEST_TRIAL_PENDING")) {
                scope.retry = undefined;
            }
            update(scope, {
                remaining: needsSession ? null : readRemaining(typeof detail === "object" ? detail?.quota : null) ?? view.remaining,
                quotaError: needsSession,
                error: getApiConnectionMessage(error) ?? (typeof message === "string" ? message : "Analisis tamu gagal. Silakan coba lagi."),
            });
        } finally {
            scope.busy = false;
            update(scope, { loading: false });
        }
    };

    const retryQuota = () => {
        const scope = active.current;
        if (scope && scope.revision === revision && !scope.controller.signal.aborted) void loadQuota(scope);
    };

    return { ...view, analyze, retryQuota };
}
