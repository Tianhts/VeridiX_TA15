import { useCallback, useEffect, useRef, useState } from "react";
import { apiClient, getApiConnectionMessage } from "@/lib/apiClient";
import { ModelJobError, runModelJob, useImageExtraction } from "@/hooks/useDetection";
import { isUsableTrialResponse, type DetectionResult, type InputSourceType } from "@/types/detector";
import { isUsableDocumentResult, type DocumentAnalysisRequest, type DocumentAnalysisResult } from "@/types/document-analysis";

const TRIAL_LIMIT = 3;
const emptyTrial = {
    remaining: null as number | null,
    result: null as DetectionResult | null,
    documentResult: null as DocumentAnalysisResult | null,
    mode: null as "claim" | "document" | null,
    loading: false,
    quotaError: false,
    error: null as string | null,
};

type TrialScope = {
    revision: number;
    controller: AbortController;
    busy: boolean;
    retry?: { key: string; id: string };
};

type TrialAnalysis =
    | { mode: "claim"; payload: { text: string; input_type: InputSourceType } }
    | { mode: "document"; payload: DocumentAnalysisRequest };

function trialFailure(error: unknown) {
    const response = (error as { response?: { status?: number; data?: { detail?: unknown } } } | null)?.response;
    const detail = response?.data?.detail;
    const structured = typeof detail === "object" && detail !== null
        ? detail as { code?: unknown; message?: unknown; quota?: unknown } : null;
    const message = typeof detail === "string" ? detail : structured?.message;
    return {
        code: structured?.code,
        status: response?.status ?? 500,
        remaining: readRemaining(structured?.quota),
        message: getApiConnectionMessage(error) ?? (error instanceof ModelJobError ? error.message
            : typeof message === "string" ? message : null),
    };
}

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
        setState(previous => scope.controller.signal.aborted ? previous : ({
            ...emptyTrial, ...(previous.revision === scope.revision ? previous : {}),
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

    const updateQuotaFromFailure = (scope: TrialScope, failure: ReturnType<typeof trialFailure>) => {
        if (failure.code === "GUEST_TRIAL_SESSION_REQUIRED") update(scope, { remaining: null, quotaError: true });
        else if (failure.remaining !== null) update(scope, { remaining: failure.remaining, quotaError: false });
    };

    const readyScope = () => {
        const scope = active.current;
        if (!scope || scope.revision !== revision || scope.busy || scope.controller.signal.aborted ||
            view.remaining === null || view.remaining === 0) return null;
        return scope;
    };

    const ocr = useImageExtraction({ revision, onRequestError: error => {
        const failure = trialFailure(error);
        const scope = active.current;
        if (scope?.revision === revision) updateQuotaFromFailure(scope, failure);
        return failure.message;
    } });

    const runAnalysis = async (analysis: TrialAnalysis) => {
        const scope = readyScope();
        if (!scope || ocr.ocrLoading) return;
        scope.busy = true;
        update(scope, { loading: true, error: null });
        try {
            const signal = scope.controller.signal;
            const key = JSON.stringify(analysis);
            if (scope.retry?.key !== key) scope.retry = { key, id: trialRequestId() };
            const payload = { request_id: scope.retry.id, ...analysis.payload };
            if (analysis.mode === "document") {
                const data = await runModelJob("/api/v1/trial/document", payload, signal, true) as {
                    document?: unknown; quota?: unknown;
                } | null;
                const remaining = readRemaining(data?.quota);
                if (remaining === null || !isUsableDocumentResult(data?.document, analysis.payload) ||
                    data.document.segments.some(segment => segment.explanation_token != null)) {
                    throw new ModelJobError("Cakupan analisis tamu tidak dapat dikonfirmasi.");
                }
                update(scope, { remaining, documentResult: data.document, result: null, mode: "document" });
            } else {
                const { data } = await apiClient.post<{ quota?: unknown }>("/api/v1/trial/text", payload,
                    { withCredentials: true, signal, timeout: 180000 });
                const remaining = readRemaining(data?.quota);
                if (remaining === null || !isUsableTrialResponse(data, analysis.payload.input_type)) {
                    throw new ModelJobError("Respons analisis tamu tidak valid. Silakan coba lagi.");
                }
                update(scope, { remaining, result: data, documentResult: null, mode: "claim" });
            }
            scope.retry = undefined;
        } catch (error: unknown) {
            const failure = trialFailure(error);
            const { code, status } = failure;
            if ((error instanceof ModelJobError && error.failed) || code === "GUEST_TRIAL_FAILED" || code === "GUEST_TRIAL_BUSY" ||
                (status < 500 && status !== 404 && code !== "GUEST_TRIAL_SESSION_REQUIRED" && code !== "GUEST_TRIAL_PENDING")) {
                scope.retry = undefined;
            }
            updateQuotaFromFailure(scope, failure);
            update(scope, { error: failure.message ?? "Analisis tamu gagal. Silakan coba lagi." });
        } finally {
            scope.busy = false;
            update(scope, { loading: false });
        }
    };

    const retryQuota = () => {
        const scope = active.current;
        if (scope && scope.revision === revision && !scope.controller.signal.aborted) void loadQuota(scope);
    };

    const analyze = (text: string, input_type: InputSourceType = "TEXT") =>
        runAnalysis({ mode: "claim", payload: { text, input_type } });

    const analyzeDocument = (payload: DocumentAnalysisRequest) => runAnalysis({ mode: "document",
        payload: payload.pages ? { pages: payload.pages } : { text: payload.text },
    });

    const extractTextFromImage: typeof ocr.extractTextFromImage = async (...args) => {
        if (!readyScope()) return null;
        return ocr.extractTextFromImage(...args);
    };

    return { ...view, ...ocr, analyze, analyzeDocument, extractTextFromImage, retryQuota };
}
