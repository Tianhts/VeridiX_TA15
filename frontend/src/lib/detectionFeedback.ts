import { apiClient } from "@/lib/apiClient";

export type FeedbackClaim = "BERPOLA HOAKS" | "TIDAK BERPOLA HOAKS";

export interface DetectionFeedbackTarget {
    detectionId: string;
    modelLabel: string | null;
    token: string | null;
}

export class FeedbackSubmissionError extends Error {}

export function requireFeedbackSession(token: string | null): asserts token is string {
    if (!token || localStorage.getItem("token") !== token) {
        throw new FeedbackSubmissionError("Sesi berubah. Tutup formulir dan periksa kembali hasil pada akun yang aktif.");
    }
}

export async function submitDetectionFeedback(target: DetectionFeedbackTarget, claim: FeedbackClaim, note: string) {
    const { detectionId, modelLabel, token } = target;
    requireFeedbackSession(token);
    const response = await apiClient.post<{ status?: string; data?: { detection_id?: string } }>("/api/v1/feedback", {
        detection_id: detectionId,
        is_agreed: claim === modelLabel,
        claimed_label: claim,
        user_notes: note.trim() || null,
    }, { headers: { Authorization: `Bearer ${token}` } });
    if (response.data?.status !== "success" || response.data?.data?.detection_id !== detectionId) {
        throw new FeedbackSubmissionError("Penyimpanan masukan belum dikonfirmasi untuk hasil ini.");
    }
}
