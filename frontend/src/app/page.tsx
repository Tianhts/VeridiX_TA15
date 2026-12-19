"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";
import { useAuth } from "@/hooks/useAuth";
import { useDetection } from "@/hooks/useDetection";
import { useGuestTrial } from "@/hooks/useGuestTrial";
import type { InputSourceType } from "@/types/detector";
import { DOCUMENT_SEGMENT_WORD_LIMIT, documentWordCount } from "@/types/document-analysis";
import type { DocumentAnalysisRequest, DocumentPage } from "@/types/document-analysis";

import UserShell from "@/components/layout/UserShell";
import HeaderStats from "@/components/layout/HeaderStats";
import GuestBanner from "@/components/shared/GuestBanner";
import NewsInputForm from "@/components/detector/NewsInputForm";
import VerdictCard from "@/components/detector/VerdictCard";
import DocumentResultCard from "@/components/detector/DocumentResultCard";

export default function Home() {
    const router = useRouter();
    const { user, ready, isGuest, sessionRevision, refreshUser } = useAuth();
    const isAdminUser = ready && user?.role === "ADMIN";
    const isRegularUser = ready && user?.role === "USER";

    const userId = user?.id ?? null;
    const analysisOwnerId = isRegularUser ? userId : null;
    const d = useDetection(analysisOwnerId);
    const trial = useGuestTrial(isGuest ? sessionRevision : null);
    const loading = isGuest ? trial.loading : d.loading;
    const analysisError = isGuest ? trial.error : d.error;
    const analysisMode = isGuest ? trial.mode : d.analysisMode;
    const explanation = isGuest ? trial : d;
    const canRequestExplanation = isGuest || isRegularUser;

    // Sesi berakhir atau pengguna berganti: bersihkan hasil dan permintaan aktif
    useEffect(() => {
        d.reset();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [analysisOwnerId]);

    // Alihkan ADMIN langsung ke /admin jika membuka beranda "/"
    useEffect(() => {
        if (isAdminUser) {
            router.replace("/admin");
        }
    }, [isAdminUser, router]);

    const analyzeDocument = async (payload: DocumentAnalysisRequest) => {
        if (isGuest) {
            await trial.analyzeDocument(payload);
            return;
        }
        if (!isRegularUser) return;
        const result = await d.detectDocument(payload.pages ? { ...payload, save_image_segments: true } : payload);
        if (result?.segments.some(segment => segment.detection_id)) await refreshUser();
    };

    const analyze = async (
        text: string,
        source: InputSourceType = "TEXT",
        imageUrl?: string | null,
        forceDocument = false,
    ) => {
        const needsDocument = forceDocument || documentWordCount(text) > DOCUMENT_SEGMENT_WORD_LIMIT;
        if (needsDocument) {
            await analyzeDocument(source === "IMAGE"
                ? { pages: [{ page_number: 1, text }] }
                : { text });
            return;
        }
        if (isGuest) {
            await trial.analyze(text, source);
            return;
        }
        if (!isRegularUser) return;
        const result = await d.detectText(text, source, imageUrl);
        if (result) await refreshUser();
    };

    // Tahan render UserShell hanya saat dialihkan ke /admin
    if (isAdminUser) {
        return (
            <div role="status" className="min-h-screen flex flex-col items-center justify-center gap-3 bg-[#f8fafc] text-xs text-slate-500">
                {/* eslint-disable-next-line @next/next/no-img-element */}
                <img src="/icon_loading/load_hijau.svg" alt="" width={192} height={192} aria-hidden="true" draggable={false} />
                <p>Mengalihkan ke Panel Admin...</p>
            </div>
        );
    }

    return (
        <UserShell>
            {isGuest && <GuestBanner remaining={trial.remaining} quotaError={trial.quotaError} onRetry={trial.retryQuota} />}

            {/* 4 Kartu Metrik Ringkasan */}
            {isRegularUser && (
                <HeaderStats
                    totalDetections={user?.total_detections ?? 0}
                    hoaxCount={user?.total_hoaxes ?? null}
                    feedbackCount={user?.total_feedbacks ?? 0}
                    isGuest={false}
                />
            )}

            {/* Grid Formulir Input dan Hasil Deteksi */}
            <div className="grid grid-cols-1 items-start gap-6 pb-6 xl:grid-cols-2">
                <div className="space-y-3 xl:sticky xl:top-24 xl:self-start">
                    <NewsInputForm
                        key={userId ?? "guest"}
                        loading={loading}
                        ocrLoading={isGuest ? trial.ocrLoading : d.ocrLoading}
                        blocked={!isGuest && !isRegularUser}
                        trialRemaining={isGuest ? trial.remaining : undefined}
                        onAnalyze={analyze}
                        onAnalyzePages={isRegularUser || isGuest ? (pages: DocumentPage[]) => analyzeDocument({ pages }) : undefined}
                        onExtractImage={isGuest ? trial.extractTextFromImage : d.extractTextFromImage}
                        ocrError={isGuest ? trial.ocrError : d.ocrError}
                    />
                    {analysisError && <p role="alert" className="text-sm text-rose-600">{analysisError}</p>}
                </div>
                {analysisMode === "document" && !loading ? (
                    <DocumentResultCard
                        result={isGuest ? trial.documentResult : d.documentResult}
                        trial={isGuest}
                        explanations={explanation.documentExplanations}
                        explanationLoadingFor={explanation.documentExplanationLoadingFor}
                        explanationError={explanation.documentExplanationError}
                        onRequestExplanation={canRequestExplanation ? explanation.requestDocumentExplanation : undefined}
                        canAct={isRegularUser}
                        onFeedbackSubmitted={refreshUser}
                    />
                ) : (
                    <VerdictCard
                        result={isGuest ? trial.result : d.result}
                        loading={loading}
                        onRequestExplanation={canRequestExplanation ? explanation.requestExplanation : undefined}
                        limeLoading={explanation.limeLoading}
                        limeError={explanation.limeError}
                        canAct={isRegularUser}
                        onFeedbackSubmitted={refreshUser}
                    />
                )}
            </div>
        </UserShell>
    );
}
