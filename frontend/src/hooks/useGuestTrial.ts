import { useCallback, useEffect, useRef, useState } from "react";
import { apiClient, getApiConnectionMessage } from "@/lib/apiClient";
import { ModelJobError, runModelJob, useImageExtraction } from "@/hooks/useDetection";
import { isUsableExplanationForText, isUsableTrialResponse } from "@/types/detector";
import type { DetectionResult, ExplanationData, InputSourceType } from "@/types/detector";
import { isUsableDocumentResult } from "@/types/document-analysis";
import type { DocumentAnalysisRequest, DocumentAnalysisResult, DocumentSegment } from "@/types/document-analysis";

const TRIAL_LIMIT = 3;
const emptyExplanation = {
    explanationLoading: null as number | "claim" | null,
    explanationError: null as { target: number | "claim"; message: string } | null,
    documentExplanations: {} as Record<number, ExplanationData>,
};
const emptyTrial = {
    ...emptyExplanation,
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
    report?: DetectionResult | DocumentAnalysisResult;
    explanation?: AbortController;
};

type TrialAnalysis =
    | { mode: "claim"; payload: { text: string; input_type: InputSourceType } }
    | { mode: "document"; payload: DocumentAnalysisRequest };

type ExplanationTarget = { text: string; scoredText: string; token: string } & (
    { target: "claim"; report: DetectionResult } | { target: number; report: DocumentAnalysisResult }
);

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

    const update = useCallback((scope: TrialScope, patch: Partial<typeof emptyTrial> |
        ((previous: typeof emptyTrial) => Partial<typeof emptyTrial>)) => {
        if (active.current !== scope || scope.controller.signal.aborted) return;
        setState(previous => {
            if (scope.controller.signal.aborted) return previous;
            const current = previous.revision === scope.revision ? previous : emptyTrial;
            return { ...current, ...(typeof patch === "function" ? patch(current) : patch), revision: scope.revision };
        });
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
        const scope: TrialScope = { revision, controller: new AbortController(), busy: false };
        active.current = scope;
        void loadQuota(scope);
        return () => {
            scope.controller.abort();
            scope.explanation?.abort();
        };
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
        scope.explanation?.abort();
        scope.explanation = undefined;
        update(scope, { loading: true, error: null, explanationLoading: null, explanationError: null });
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
                if (remaining === null || !isUsableDocumentResult(data?.document, analysis.payload)) {
                    throw new ModelJobError("Cakupan analisis tamu tidak dapat dikonfirmasi.");
                }
                scope.report = data.document;
                update(scope, { ...emptyExplanation, remaining, documentResult: data.document, result: null, mode: "document" });
            } else {
                const { data } = await apiClient.post<{ quota?: unknown }>("/api/v1/trial/text", payload,
                    { withCredentials: true, signal, timeout: 180000 });
                const remaining = readRemaining(data?.quota);
                if (remaining === null || !isUsableTrialResponse(data, analysis.payload.input_type)) {
                    throw new ModelJobError("Respons analisis tamu tidak valid. Silakan coba lagi.");
                }
                scope.report = data;
                update(scope, { ...emptyExplanation, remaining, result: data, documentResult: null, mode: "claim" });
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

    const explain = async (request: ExplanationTarget) => {
        const scope = active.current;
        if (!scope || scope.revision !== revision || scope.report !== request.report ||
            scope.busy || scope.controller.signal.aborted || scope.explanation) return;
        const controller = new AbortController();
        const isCurrent = () => active.current === scope && scope.explanation === controller && !controller.signal.aborted;
        scope.explanation = controller;
        update(scope, { explanationLoading: request.target, explanationError: null });
        try {
            const data = await runModelJob("/api/v1/trial/explain", {
                text: request.text, explanation_token: request.token,
            }, controller.signal, true);
            if (!isCurrent()) return;
            if (!isUsableExplanationForText(data, request.scoredText)) {
                throw new ModelJobError("Respons LIME tidak sesuai dengan teks yang dinilai.");
            }
            if (request.target === "claim") {
                const result = { ...request.report, data: { ...request.report.data, explanation: data.explanation } };
                scope.report = result;
                update(scope, { result });
            } else {
                const startChar = request.target;
                update(scope, previous => ({ documentExplanations: {
                    ...previous.documentExplanations, [startChar]: data.explanation,
                } }));
            }
        } catch (error: unknown) {
            if (!isCurrent()) return;
            update(scope, { explanationError: { target: request.target,
                message: trialFailure(error).message ?? "Penjelasan gagal dibuat. Hasil analisis tetap tersedia.",
            } });
        } finally {
            if (isCurrent()) {
                scope.explanation = undefined;
                update(scope, { explanationLoading: null });
            }
        }
    };

    const requestExplanation = async () => {
        const report = view.result;
        if (!report || report.status !== "success" || report.data.explanation?.explanation_available) return;
        const { input_text: text, teks_dinilai: scoredText, explanation_token: token } = report.data;
        if (text && scoredText && token) await explain({ target: "claim", report, text, scoredText, token });
    };

    const requestDocumentExplanation = async (segment: DocumentSegment) => {
        const report = view.documentResult;
        const { text, start_char: target, explanation_token: token, status } = segment;
        if (!report?.segments.includes(segment) || (status !== "dinilai" && status !== "ambigu") ||
            !token || view.documentExplanations[target]) return;
        await explain({ target, report, text, scoredText: text, token });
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

    const { explanationLoading, explanationError, ...trial } = view;
    return { ...trial, ...ocr, analyze, analyzeDocument, extractTextFromImage, retryQuota,
        requestExplanation, requestDocumentExplanation,
        limeLoading: explanationLoading === "claim",
        limeError: explanationError?.target === "claim" ? explanationError.message : null,
        documentExplanationLoadingFor: typeof explanationLoading === "number" ? explanationLoading : null,
        documentExplanationError: typeof explanationError?.target === "number"
            ? { startChar: explanationError.target, message: explanationError.message } : null,
    };
}
