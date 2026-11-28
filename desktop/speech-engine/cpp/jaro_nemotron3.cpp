// jaro_nemotron3.cpp - Native ggml Metal/CPU implementation of
// nvidia/Nemotron-3-Diarization (8-speaker streaming/offline neural diarizer).
//
// Loads `nemotron3/model.safetensors` directly (converting 2D weight matrices
// to F16 on Metal/CPU while preserving 1D norms/biases in F32), eliminating
// PyTorch and releasing 100% of Metal memory on unload.

#include "ggml-alloc.h"
#include "ggml-backend.h"
#include "ggml-cpu.h"
#include "ggml.h"
#include "transcribe-backend.h"
#include "transcribe-load-common.h"
#include "transcribe.h"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <limits>
#include <map>
#include <memory>
#include <numeric>
#include <string>
#include <vector>

namespace jaro::nemotron3 {

namespace {

constexpr int   kSampleRate         = 16000;
constexpr int   kNumMels            = 128;
constexpr int   kNfft               = 512;
constexpr int   kNumFreqBins        = kNfft / 2 + 1;  // 257
constexpr int   kWinLength          = 400;
constexpr int   kHopLength          = 160;
constexpr float kPreemphasis        = 0.97f;
constexpr float kLogZeroGuard       = 5.9604644775390625e-8f;  // 2^-24
constexpr int   kSubsampling        = 8;
constexpr int   kHiddenSize         = 512;
constexpr int   kNumHeads           = 8;
constexpr int   kHeadDim            = kHiddenSize / kNumHeads;  // 64
constexpr int   kFfnDim             = 2048;
constexpr int   kNumLayers          = 31;
constexpr int   kHeadHidden         = 192;
constexpr int   kNumSpeakers        = 8;
constexpr float kRopeTheta          = 10000.0f;
constexpr float kLayerNormEps       = 1e-5f;

// Streaming cache defaults matching nvidia/Nemotron-3-Diarization config.json.
constexpr int   kSpkCacheLen        = 264;
constexpr int   kSilFramesPerSpk    = 1;
constexpr float kPredScoreThresh    = 0.25f;
constexpr float kLatestScoreBoost   = 0.05f;
constexpr float kMinPosScoresRate   = 0.5f;
constexpr float kStrongBoostRate    = 0.75f;
constexpr float kWeakBoostRate      = 1.5f;

// ---------------------------------------------------------------------------
// Minimal safetensors header parser (reads F32 tensors directly from disk)
// ---------------------------------------------------------------------------

struct TensorSpan {
    std::string          dtype;
    std::vector<int64_t> shape;
    uint64_t             begin = 0;
    uint64_t             end   = 0;
};

struct JsonCursor {
    const std::string & s;
    size_t              pos = 0;

    void skip_ws() {
        while (pos < s.size() && (s[pos] == ' ' || s[pos] == '\n' || s[pos] == '\r' || s[pos] == '\t')) {
            ++pos;
        }
    }

    bool consume(char c) {
        skip_ws();
        if (pos < s.size() && s[pos] == c) {
            ++pos;
            return true;
        }
        return false;
    }

    bool parse_string(std::string & out) {
        skip_ws();
        if (pos >= s.size() || s[pos] != '"') {
            return false;
        }
        ++pos;
        out.clear();
        while (pos < s.size()) {
            char c = s[pos++];
            if (c == '"') {
                return true;
            }
            if (c == '\\' && pos < s.size()) {
                char esc = s[pos++];
                switch (esc) {
                    case '"':  out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/':  out.push_back('/'); break;
                    case 'n':  out.push_back('\n'); break;
                    case 'r':  out.push_back('\r'); break;
                    case 't':  out.push_back('\t'); break;
                    default:   out.push_back(esc); break;
                }
            } else {
                out.push_back(c);
            }
        }
        return false;
    }

    bool parse_uint(uint64_t & out) {
        skip_ws();
        if (pos >= s.size() || s[pos] < '0' || s[pos] > '9') {
            return false;
        }
        uint64_t v = 0;
        while (pos < s.size() && s[pos] >= '0' && s[pos] <= '9') {
            v = v * 10 + static_cast<uint64_t>(s[pos++] - '0');
        }
        out = v;
        return true;
    }

    bool skip_value() {
        skip_ws();
        if (pos >= s.size()) {
            return false;
        }
        char c = s[pos];
        if (c == '"') {
            std::string dummy;
            return parse_string(dummy);
        }
        if (c == '{') {
            ++pos;
            if (consume('}')) return true;
            while (true) {
                std::string k;
                if (!parse_string(k) || !consume(':') || !skip_value()) return false;
                if (consume('}')) return true;
                if (!consume(',')) return false;
            }
        }
        if (c == '[') {
            ++pos;
            if (consume(']')) return true;
            while (true) {
                if (!skip_value()) return false;
                if (consume(']')) return true;
                if (!consume(',')) return false;
            }
        }
        while (pos < s.size() && s[pos] != ',' && s[pos] != '}' && s[pos] != ']' &&
               s[pos] != ' ' && s[pos] != '\n' && s[pos] != '\r' && s[pos] != '\t') {
            ++pos;
        }
        return true;
    }
};

bool parse_safetensors_header(const std::string & json, std::map<std::string, TensorSpan> & out) {
    JsonCursor cur{ json, 0 };
    if (!cur.consume('{')) return false;
    if (cur.consume('}')) return true;
    while (true) {
        std::string key;
        if (!cur.parse_string(key) || !cur.consume(':')) return false;
        if (key == "__metadata__") {
            if (!cur.skip_value()) return false;
        } else {
            if (!cur.consume('{')) return false;
            TensorSpan span;
            if (!cur.consume('}')) {
                while (true) {
                    std::string fkey;
                    if (!cur.parse_string(fkey) || !cur.consume(':')) return false;
                    if (fkey == "dtype") {
                        if (!cur.parse_string(span.dtype)) return false;
                    } else if (fkey == "shape") {
                        if (!cur.consume('[')) return false;
                        if (!cur.consume(']')) {
                            while (true) {
                                uint64_t dim = 0;
                                if (!cur.parse_uint(dim)) return false;
                                span.shape.push_back(static_cast<int64_t>(dim));
                                if (cur.consume(']')) break;
                                if (!cur.consume(',')) return false;
                            }
                        }
                    } else if (fkey == "data_offsets") {
                        if (!cur.consume('[') || !cur.parse_uint(span.begin) || !cur.consume(',') ||
                            !cur.parse_uint(span.end) || !cur.consume(']')) {
                            return false;
                        }
                    } else {
                        if (!cur.skip_value()) return false;
                    }
                    if (cur.consume('}')) break;
                    if (!cur.consume(',')) return false;
                }
            }
            out[std::move(key)] = std::move(span);
        }
        if (cur.consume('}')) return true;
        if (!cur.consume(',')) return false;
    }
}

// ---------------------------------------------------------------------------
// Exact Slaney Mel Filterbank + 512-point Radix-2 FFT + Nemotron STFT
// ---------------------------------------------------------------------------

double hz_to_mel_slaney(double freq) {
    constexpr double f_sp          = 200.0 / 3.0;
    constexpr double min_log_hz    = 1000.0;
    constexpr double min_log_mel   = min_log_hz / f_sp;
    const double     logstep       = std::log(6.4) / 27.0;
    if (freq >= min_log_hz) {
        return min_log_mel + std::log(freq / min_log_hz) / logstep;
    }
    return freq / f_sp;
}

double mel_to_hz_slaney(double mel) {
    constexpr double f_sp          = 200.0 / 3.0;
    constexpr double min_log_hz    = 1000.0;
    constexpr double min_log_mel   = min_log_hz / f_sp;
    const double     logstep       = std::log(6.4) / 27.0;
    if (mel >= min_log_mel) {
        return min_log_hz * std::exp(logstep * (mel - min_log_mel));
    }
    return f_sp * mel;
}

struct MelFrontend {
    std::vector<float> window;       // [kNfft], 400-sample symmetric Hann centered in 512
    std::vector<float> mel_filters;  // [kNumMels * kNumFreqBins] row-major
    std::vector<float> cos_table;    // FFT twiddles
    std::vector<float> sin_table;

    MelFrontend() {
        // Symmetric Hann window (periodic=False), centered inside n_fft=512.
        window.assign(kNfft, 0.0f);
        const int pad = (kNfft - kWinLength) / 2;  // 56
        for (int i = 0; i < kWinLength; ++i) {
            const double angle = 2.0 * M_PI * static_cast<double>(i) / static_cast<double>(kWinLength - 1);
            window[pad + i]    = static_cast<float>(0.5 - 0.5 * std::cos(angle));
        }

        // Slaney mel filterbank matching transformers.audio_utils.mel_filter_bank(..., norm="slaney", mel_scale="slaney").
        mel_filters.assign(kNumMels * kNumFreqBins, 0.0f);
        const double mel_min = hz_to_mel_slaney(0.0);
        const double mel_max = hz_to_mel_slaney(static_cast<double>(kSampleRate) * 0.5);
        std::vector<double> filter_freqs(kNumMels + 2);
        for (int i = 0; i < kNumMels + 2; ++i) {
            const double m = mel_min + (mel_max - mel_min) * static_cast<double>(i) / static_cast<double>(kNumMels + 1);
            filter_freqs[i] = mel_to_hz_slaney(m);
        }
        std::vector<double> fft_freqs(kNumFreqBins);
        for (int k = 0; k < kNumFreqBins; ++k) {
            fft_freqs[k] = static_cast<double>(k) * (static_cast<double>(kSampleRate) * 0.5) / static_cast<double>(kNumFreqBins - 1);
        }
        for (int m = 0; m < kNumMels; ++m) {
            const double f_left   = filter_freqs[m];
            const double f_center = filter_freqs[m + 1];
            const double f_right  = filter_freqs[m + 2];
            const double enorm    = 2.0 / (f_right - f_left);
            for (int k = 0; k < kNumFreqBins; ++k) {
                const double f     = fft_freqs[k];
                const double down  = (f - f_left) / (f_center - f_left);
                const double up    = (f_right - f) / (f_right - f_center);
                const double val   = std::max(0.0, std::min(down, up)) * enorm;
                mel_filters[m * kNumFreqBins + k] = static_cast<float>(val);
            }
        }

        // Precompute radix-2 FFT twiddles for N = 512.
        cos_table.resize(kNfft / 2);
        sin_table.resize(kNfft / 2);
        for (int i = 0; i < kNfft / 2; ++i) {
            const double a = -2.0 * M_PI * static_cast<double>(i) / static_cast<double>(kNfft);
            cos_table[i]   = static_cast<float>(std::cos(a));
            sin_table[i]   = static_cast<float>(std::sin(a));
        }
    }

    void fft512(float * re, float * im) const {
        // Bit-reversal permutation.
        for (int i = 1, j = 0; i < kNfft; ++i) {
            int bit = kNfft >> 1;
            for (; j & bit; bit >>= 1) {
                j ^= bit;
            }
            j ^= bit;
            if (i < j) {
                std::swap(re[i], re[j]);
                std::swap(im[i], im[j]);
            }
        }
        for (int len = 2; len <= kNfft; len <<= 1) {
            const int half = len >> 1;
            const int step = kNfft / len;
            for (int i = 0; i < kNfft; i += len) {
                for (int j = 0; j < half; ++j) {
                    const float wr = cos_table[j * step];
                    const float wi = sin_table[j * step];
                    const float tr = wr * re[i + j + half] - wi * im[i + j + half];
                    const float ti = wr * im[i + j + half] + wi * re[i + j + half];
                    re[i + j + half] = re[i + j] - tr;
                    im[i + j + half] = im[i + j] - ti;
                    re[i + j] += tr;
                    im[i + j] += ti;
                }
            }
        }
    }

    // Extract log-mel features [n_frames, kNumMels] row-major, matching
    // NemotronAsrStreamingFeatureExtractor(__call__) + Nemotron3DiarizationProcessor.
    int extract(const float * audio, int n_samples, bool center, bool is_last, std::vector<float> & out_mel) const {
        if (n_samples <= 0) {
            out_mel.clear();
            return 0;
        }
        // 1. Preemphasis
        std::vector<float> pre(static_cast<size_t>(n_samples));
        pre[0] = audio[0];
        for (int i = 1; i < n_samples; ++i) {
            pre[i] = audio[i] - kPreemphasis * audio[i - 1];
        }
        // 2. Last chunk uncentered tail zero-padding (after preemphasis)
        if (is_last && !center) {
            const int tail_pad = kNfft / 2 - kHopLength;  // 96
            pre.resize(pre.size() + static_cast<size_t>(tail_pad), 0.0f);
        }
        const int L = static_cast<int>(pre.size());
        const int n_frames = center ? (L / kHopLength) : ((L >= kNfft) ? ((L - kNfft) / kHopLength + 1) : 0);
        if (n_frames <= 0) {
            out_mel.clear();
            return 0;
        }

        // 3. Optional center=True constant zero padding (n_fft/2 on each side)
        const int pad = center ? (kNfft / 2) : 0;
        std::vector<float> padded;
        const float *      src = pre.data();
        if (pad > 0) {
            padded.assign(static_cast<size_t>(L + 2 * pad), 0.0f);
            std::memcpy(padded.data() + pad, pre.data(), static_cast<size_t>(L) * sizeof(float));
            src = padded.data();
        }

        out_mel.resize(static_cast<size_t>(n_frames) * kNumMels);
        float re[kNfft];
        float im[kNfft];
        float pow_spec[kNumFreqBins];

        for (int t = 0; t < n_frames; ++t) {
            const float * frame = src + static_cast<size_t>(t) * kHopLength;
            for (int i = 0; i < kNfft; ++i) {
                re[i] = frame[i] * window[i];
                im[i] = 0.0f;
            }
            fft512(re, im);
            for (int k = 0; k < kNumFreqBins; ++k) {
                pow_spec[k] = re[k] * re[k] + im[k] * im[k];
            }
            float * dst = out_mel.data() + static_cast<size_t>(t) * kNumMels;
            for (int m = 0; m < kNumMels; ++m) {
                const float * filt = mel_filters.data() + static_cast<size_t>(m) * kNumFreqBins;
                float         acc  = 0.0f;
                for (int k = 0; k < kNumFreqBins; ++k) {
                    acc += filt[k] * pow_spec[k];
                }
                dst[m] = std::log(acc + kLogZeroGuard);
            }
        }
        return n_frames;
    }
};

// ---------------------------------------------------------------------------
// Model weights on ggml backend (Metal or CPU)
// ---------------------------------------------------------------------------

struct LayerWeights {
    ggml_tensor * ln1_w = nullptr;
    ggml_tensor * ln1_b = nullptr;
    ggml_tensor * q_w   = nullptr;
    ggml_tensor * k_w   = nullptr;
    ggml_tensor * v_w   = nullptr;
    ggml_tensor * o_w   = nullptr;
    ggml_tensor * o_b   = nullptr;
    ggml_tensor * ln2_w = nullptr;
    ggml_tensor * ln2_b = nullptr;
    ggml_tensor * fc1_w = nullptr;
    ggml_tensor * fc1_b = nullptr;
    ggml_tensor * fc2_w = nullptr;
    ggml_tensor * fc2_b = nullptr;
};

struct NemotronModel {
    transcribe::BackendPlan plan;
    ggml_context *          ctx_weights = nullptr;
    ggml_backend_buffer_t   buf_weights = nullptr;

    ggml_tensor * in_ln_w   = nullptr;  // [512] F32
    ggml_tensor * in_ln_b   = nullptr;  // [512] F32
    LayerWeights  layers[kNumLayers];
    ggml_tensor * out_ln_w  = nullptr;  // [512] F32
    ggml_tensor * out_ln_b  = nullptr;  // [512] F32
    ggml_tensor * proj_w    = nullptr;  // [512, 192] F16
    ggml_tensor * proj_b    = nullptr;  // [192] F32
    // Subpixel conv1d (k=3, p=1) split into 3 tap matrices [192, 1536] F16 + bias [1536] F32.
    ggml_tensor * up_w0     = nullptr;
    ggml_tensor * up_w1     = nullptr;
    ggml_tensor * up_w2     = nullptr;
    ggml_tensor * up_b      = nullptr;
    ggml_tensor * cls_d_w   = nullptr;  // [192, 192] F16
    ggml_tensor * cls_d_b   = nullptr;  // [192] F32
    ggml_tensor * cls_o_w   = nullptr;  // [192, 8] F16
    ggml_tensor * cls_o_b   = nullptr;  // [8] F32

    // Host copy of embed_w [512, 1024] F32 (only 2 MB!) and silence_embeds [512] F32
    // so FeatureStacking runs in <0.1 ms on host without a separate GPU graph.
    std::vector<float> embed_w_host;
    std::vector<float> silence_embeds;

    MelFrontend mel;
    std::string device_name;

    ~NemotronModel() {
        if (buf_weights != nullptr) {
            transcribe::safe_buffer_free(buf_weights);
            buf_weights = nullptr;
        }
        if (ctx_weights != nullptr) {
            ggml_free(ctx_weights);
            ctx_weights = nullptr;
        }
        for (auto it = plan.scheduler_list.rbegin(); it != plan.scheduler_list.rend(); ++it) {
            transcribe::safe_backend_free(*it);
        }
        plan.scheduler_list.clear();
        plan.primary = nullptr;
    }
};

// ---------------------------------------------------------------------------
// Streaming speaker cache (exact port of Nemotron3DiarizationSpeakerCache)
// ---------------------------------------------------------------------------

struct SpeakerCache {
    int   fifo_length;
    int   update_period;
    int   cache_length;
    int   num_sil_frames;
    int   min_pos_scores;
    int   num_strong_boost;
    int   num_weak_boost;

    std::vector<float> embeds;  // [num_cache_frames * kHiddenSize]
    std::vector<float> probs;   // [num_cache_frames * kNumSpeakers]
    std::vector<float> fifo;    // [num_fifo_frames * kHiddenSize]
    int                num_cache_frames = 0;
    int                num_fifo_frames  = 0;
    bool               is_compressed    = false;

    explicit SpeakerCache(bool live)
        : fifo_length(live ? 264 : 40),
          update_period(live ? 222 : 300),
          cache_length(kSpkCacheLen),
          num_sil_frames(kSilFramesPerSpk) {
        const int budget = cache_length / kNumSpeakers - num_sil_frames;
        min_pos_scores   = static_cast<int>(std::floor(budget * kMinPosScoresRate));
        num_strong_boost = static_cast<int>(std::floor(budget * kStrongBoostRate));
        num_weak_boost   = static_cast<int>(std::floor(budget * kWeakBoostRate));
    }

    void reset() {
        embeds.clear();
        probs.clear();
        fifo.clear();
        num_cache_frames = 0;
        num_fifo_frames  = 0;
        is_compressed    = false;
    }

    void get_cached_embeds(std::vector<float> & out) const {
        const size_t n_c = static_cast<size_t>(num_cache_frames) * kHiddenSize;
        const size_t n_f = static_cast<size_t>(num_fifo_frames) * kHiddenSize;
        out.resize(n_c + n_f);
        if (n_c > 0) std::memcpy(out.data(), embeds.data(), n_c * sizeof(float));
        if (n_f > 0) std::memcpy(out.data() + n_c, fifo.data(), n_f * sizeof(float));
    }

    static void boost_topk(std::vector<float> & scores, int num_frames, int k, float boost) {
        if (k <= 0 || num_frames <= 0) return;
        const int kk = std::min(k, num_frames);
        std::vector<int> idx(static_cast<size_t>(num_frames));
        for (int s = 0; s < kNumSpeakers; ++s) {
            std::iota(idx.begin(), idx.end(), 0);
            std::nth_element(idx.begin(), idx.begin() + kk, idx.end(), [&](int a, int b) {
                return scores[static_cast<size_t>(a) * kNumSpeakers + s] >
                       scores[static_cast<size_t>(b) * kNumSpeakers + s];
            });
            for (int i = 0; i < kk; ++i) {
                scores[static_cast<size_t>(idx[i]) * kNumSpeakers + s] += boost;
            }
        }
    }

    void compress(std::vector<float> &       c_embeds,
                  std::vector<float> &       c_probs,
                  int                        num_frames,
                  const std::vector<float> & silence_embeds) {
        const float neg_inf = -std::numeric_limits<float>::infinity();
        const float pos_inf = std::numeric_limits<float>::infinity();
        const float log_half = std::log(0.5f);

        // 1. _get_frame_scores
        std::vector<float> scores(static_cast<size_t>(num_frames) * kNumSpeakers, neg_inf);
        int pos_counts[kNumSpeakers] = { 0 };
        for (int f = 0; f < num_frames; ++f) {
            float lp[kNumSpeakers];
            float lc[kNumSpeakers];
            float sum_lc = 0.0f;
            for (int s = 0; s < kNumSpeakers; ++s) {
                const float p = c_probs[static_cast<size_t>(f) * kNumSpeakers + s];
                lp[s] = std::log(std::max(p, kPredScoreThresh));
                lc[s] = std::log(std::max(1.0f - p, kPredScoreThresh));
                sum_lc += lc[s];
            }
            for (int s = 0; s < kNumSpeakers; ++s) {
                const float p = c_probs[static_cast<size_t>(f) * kNumSpeakers + s];
                if (p > 0.5f) {
                    const float sc = lp[s] - lc[s] + sum_lc - log_half;
                    scores[static_cast<size_t>(f) * kNumSpeakers + s] = sc;
                    if (sc > 0.0f) {
                        pos_counts[s]++;
                    }
                }
            }
        }
        for (int s = 0; s < kNumSpeakers; ++s) {
            if (pos_counts[s] >= min_pos_scores) {
                for (int f = 0; f < num_frames; ++f) {
                    float & sc = scores[static_cast<size_t>(f) * kNumSpeakers + s];
                    if (sc <= 0.0f && std::isfinite(sc)) {
                        sc = neg_inf;
                    }
                }
            }
        }

        // 2. Boost latest frames (popped from FIFO) + topk strong/weak boosts
        for (int f = cache_length; f < num_frames; ++f) {
            for (int s = 0; s < kNumSpeakers; ++s) {
                scores[static_cast<size_t>(f) * kNumSpeakers + s] += kLatestScoreBoost;
            }
        }
        boost_topk(scores, num_frames, num_strong_boost, -2.0f * log_half);
        boost_topk(scores, num_frames, num_weak_boost, -log_half);

        // 3. Pad with num_sil_frames of +inf per speaker, flatten [speaker, frame]
        const int num_scored = num_frames + num_sil_frames;
        const int total_flat = num_scored * kNumSpeakers;
        const int sentinel   = total_flat;
        std::vector<float> flat_scores(static_cast<size_t>(total_flat));
        for (int s = 0; s < kNumSpeakers; ++s) {
            for (int f = 0; f < num_frames; ++f) {
                flat_scores[static_cast<size_t>(s) * num_scored + f] =
                    scores[static_cast<size_t>(f) * kNumSpeakers + s];
            }
            for (int f = num_frames; f < num_scored; ++f) {
                flat_scores[static_cast<size_t>(s) * num_scored + f] = pos_inf;
            }
        }

        // 4. Select top cache_length entries, replace -inf with sentinel, sort indices
        std::vector<int> flat_idx(static_cast<size_t>(total_flat));
        std::iota(flat_idx.begin(), flat_idx.end(), 0);
        std::nth_element(flat_idx.begin(), flat_idx.begin() + cache_length, flat_idx.end(), [&](int a, int b) {
            return flat_scores[a] > flat_scores[b];
        });
        std::vector<int> chosen(static_cast<size_t>(cache_length));
        for (int i = 0; i < cache_length; ++i) {
            const int idx = flat_idx[i];
            chosen[i]     = (flat_scores[idx] == neg_inf) ? sentinel : idx;
        }
        std::sort(chosen.begin(), chosen.end());

        // 5. Gather compressed embeds and probs (sentinel -> silence_embeds / zeros)
        std::vector<float> new_embeds(static_cast<size_t>(cache_length) * kHiddenSize, 0.0f);
        std::vector<float> new_probs(static_cast<size_t>(cache_length) * kNumSpeakers, 0.0f);
        for (int i = 0; i < cache_length; ++i) {
            const int f_idx = (chosen[i] == sentinel) ? num_frames : std::min(chosen[i] % num_scored, num_frames);
            float *   dst_e = new_embeds.data() + static_cast<size_t>(i) * kHiddenSize;
            float *   dst_p = new_probs.data() + static_cast<size_t>(i) * kNumSpeakers;
            if (f_idx == num_frames) {
                std::memcpy(dst_e, silence_embeds.data(), kHiddenSize * sizeof(float));
                // probs remain zero
            } else {
                std::memcpy(dst_e, c_embeds.data() + static_cast<size_t>(f_idx) * kHiddenSize,
                            kHiddenSize * sizeof(float));
                std::memcpy(dst_p, c_probs.data() + static_cast<size_t>(f_idx) * kNumSpeakers,
                            kNumSpeakers * sizeof(float));
            }
        }
        c_embeds.swap(new_embeds);
        c_probs.swap(new_probs);
    }

    void update(const std::vector<float> & chunk_input_embeds,
                const std::vector<float> & chunk_logits,
                int                        T_in,
                const std::vector<float> & silence_embeds,
                int                        num_chunk_frames) {
        // Pool sigmoid(logits) over subsampling=8 mel frames per encoder frame.
        std::vector<float> pooled(static_cast<size_t>(T_in) * kNumSpeakers, 0.0f);
        for (int t = 0; t < T_in; ++t) {
            for (int sub = 0; sub < kSubsampling; ++sub) {
                const float * lg = chunk_logits.data() + static_cast<size_t>(t * kSubsampling + sub) * kNumSpeakers;
                for (int s = 0; s < kNumSpeakers; ++s) {
                    const float p = 1.0f / (1.0f + std::exp(-lg[s]));
                    pooled[static_cast<size_t>(t) * kNumSpeakers + s] += p;
                }
            }
            for (int s = 0; s < kNumSpeakers; ++s) {
                pooled[static_cast<size_t>(t) * kNumSpeakers + s] /= static_cast<float>(kSubsampling);
            }
        }

        const int chunk_start = num_cache_frames + num_fifo_frames;
        // Append chunk_embeds to fifo
        const int          new_fifo_total = num_fifo_frames + num_chunk_frames;
        std::vector<float> fifo_embeds(static_cast<size_t>(new_fifo_total) * kHiddenSize);
        if (num_fifo_frames > 0) {
            std::memcpy(fifo_embeds.data(), fifo.data(),
                        static_cast<size_t>(num_fifo_frames) * kHiddenSize * sizeof(float));
        }
        std::memcpy(fifo_embeds.data() + static_cast<size_t>(num_fifo_frames) * kHiddenSize,
                    chunk_input_embeds.data() + static_cast<size_t>(chunk_start) * kHiddenSize,
                    static_cast<size_t>(num_chunk_frames) * kHiddenSize * sizeof(float));

        int num_popped = 0;
        if (new_fifo_total > fifo_length) {
            num_popped = std::min(std::max(update_period, new_fifo_total - fifo_length), new_fifo_total);
        }

        if (num_popped > 0) {
            // Collect fifo_probs (existing fifo + new chunk frames)
            std::vector<float> fifo_probs(static_cast<size_t>(new_fifo_total) * kNumSpeakers);
            if (num_fifo_frames > 0) {
                std::memcpy(fifo_probs.data(),
                            pooled.data() + static_cast<size_t>(num_cache_frames) * kNumSpeakers,
                            static_cast<size_t>(num_fifo_frames) * kNumSpeakers * sizeof(float));
            }
            std::memcpy(fifo_probs.data() + static_cast<size_t>(num_fifo_frames) * kNumSpeakers,
                        pooled.data() + static_cast<size_t>(chunk_start) * kNumSpeakers,
                        static_cast<size_t>(num_chunk_frames) * kNumSpeakers * sizeof(float));

            const int          total_cache = num_cache_frames + num_popped;
            std::vector<float> cache_embeds(static_cast<size_t>(total_cache) * kHiddenSize);
            std::vector<float> cache_probs(static_cast<size_t>(total_cache) * kNumSpeakers);
            if (num_cache_frames > 0) {
                std::memcpy(cache_embeds.data(), embeds.data(),
                            static_cast<size_t>(num_cache_frames) * kHiddenSize * sizeof(float));
                const float * src_p = is_compressed ? probs.data() : pooled.data();
                std::memcpy(cache_probs.data(), src_p,
                            static_cast<size_t>(num_cache_frames) * kNumSpeakers * sizeof(float));
            }
            std::memcpy(cache_embeds.data() + static_cast<size_t>(num_cache_frames) * kHiddenSize,
                        fifo_embeds.data(), static_cast<size_t>(num_popped) * kHiddenSize * sizeof(float));
            std::memcpy(cache_probs.data() + static_cast<size_t>(num_cache_frames) * kNumSpeakers,
                        fifo_probs.data(), static_cast<size_t>(num_popped) * kNumSpeakers * sizeof(float));

            if (total_cache > cache_length) {
                compress(cache_embeds, cache_probs, total_cache, silence_embeds);
                is_compressed    = true;
                num_cache_frames = cache_length;
            } else {
                num_cache_frames = total_cache;
            }
            embeds.swap(cache_embeds);
            probs.swap(cache_probs);

            const int rem = new_fifo_total - num_popped;
            fifo.resize(static_cast<size_t>(rem) * kHiddenSize);
            if (rem > 0) {
                std::memcpy(fifo.data(), fifo_embeds.data() + static_cast<size_t>(num_popped) * kHiddenSize,
                            static_cast<size_t>(rem) * kHiddenSize * sizeof(float));
            }
            num_fifo_frames = rem;
        } else {
            fifo.swap(fifo_embeds);
            num_fifo_frames = new_fifo_total;
        }
    }
};

// ---------------------------------------------------------------------------
// GGML Graph Execution for one chunk
// ---------------------------------------------------------------------------

ggml_tensor * layer_norm(ggml_context * ctx, ggml_tensor * x, ggml_tensor * w, ggml_tensor * b) {
    x = ggml_norm(ctx, x, kLayerNormEps);
    x = ggml_mul(ctx, x, w);
    return ggml_add(ctx, x, b);
}

ggml_tensor * linear(ggml_context * ctx, ggml_tensor * x, ggml_tensor * w, ggml_tensor * b = nullptr) {
    ggml_tensor * y = ggml_mul_mat(ctx, w, x);
    if (b != nullptr) {
        y = ggml_add(ctx, y, b);
    }
    return y;
}

bool run_chunk_graph(const NemotronModel &      model,
                     ggml_backend_sched_t       sched,
                     const std::vector<float> & chunk_input_embeds,
                     int                        T_in,
                     std::vector<float> &       out_logits) {
    if (sched == nullptr) return false;
    ggml_backend_sched_reset(sched);

    const size_t     mem_size = ggml_tensor_overhead() * 2048 + ggml_graph_overhead_custom(4096, false);
    ggml_init_params gp{ mem_size, nullptr, true };
    ggml_context *   ctx = ggml_init(gp);
    if (ctx == nullptr) {
        return false;
    }

    ggml_tensor * inp = ggml_new_tensor_2d(ctx, GGML_TYPE_F32, kHiddenSize, T_in);
    ggml_set_input(inp);
    ggml_tensor * pos = ggml_new_tensor_1d(ctx, GGML_TYPE_I32, T_in);
    ggml_set_input(pos);
    ggml_tensor * zero_col = ggml_new_tensor_2d(ctx, GGML_TYPE_F32, kHeadHidden * kSubsampling, 1);
    ggml_set_input(zero_col);

    ggml_tensor * x = layer_norm(ctx, inp, model.in_ln_w, model.in_ln_b);

    const float scale = 1.0f / std::sqrt(static_cast<float>(kHeadDim));
    for (int l = 0; l < kNumLayers; ++l) {
        const LayerWeights & lw = model.layers[l];
        ggml_tensor *        h  = layer_norm(ctx, x, lw.ln1_w, lw.ln1_b);

        ggml_tensor * q = ggml_mul_mat(ctx, lw.q_w, h);  // [512, T_in]
        ggml_tensor * k = ggml_mul_mat(ctx, lw.k_w, h);
        ggml_tensor * v = ggml_mul_mat(ctx, lw.v_w, h);

        q = ggml_reshape_3d(ctx, q, kHeadDim, kNumHeads, T_in);
        k = ggml_reshape_3d(ctx, k, kHeadDim, kNumHeads, T_in);
        v = ggml_reshape_3d(ctx, v, kHeadDim, kNumHeads, T_in);

        q = ggml_rope_ext(ctx, q, pos, nullptr, kHeadDim, GGML_ROPE_TYPE_NEOX, 0, kRopeTheta, 1.0f, 0.0f, 1.0f, 0.0f, 0.0f);
        k = ggml_rope_ext(ctx, k, pos, nullptr, kHeadDim, GGML_ROPE_TYPE_NEOX, 0, kRopeTheta, 1.0f, 0.0f, 1.0f, 0.0f, 0.0f);

        // Permute to [head_dim, T_in, n_heads] for Q, K and [T_in, head_dim, n_heads] for V
        q = ggml_permute(ctx, q, 0, 2, 1, 3);
        k = ggml_permute(ctx, k, 0, 2, 1, 3);
        v = ggml_cont(ctx, ggml_permute(ctx, v, 1, 2, 0, 3));  // [T_in, head_dim, n_heads]

        ggml_tensor * kq = ggml_mul_mat(ctx, k, q);  // [T_in_k, T_in_q, n_heads]
        kq               = ggml_soft_max_ext(ctx, kq, nullptr, scale, 0.0f);
        ggml_tensor * av = ggml_mul_mat(ctx, v, kq);  // [head_dim, T_in_q, n_heads]
        av               = ggml_cont(ctx, ggml_permute(ctx, av, 0, 2, 1, 3));  // [head_dim, n_heads, T_in]
        av               = ggml_reshape_2d(ctx, av, kHiddenSize, T_in);
        av               = linear(ctx, av, lw.o_w, lw.o_b);
        x                = ggml_add(ctx, x, av);

        ggml_tensor * h2 = layer_norm(ctx, x, lw.ln2_w, lw.ln2_b);
        ggml_tensor * ff = linear(ctx, h2, lw.fc1_w, lw.fc1_b);
        ff               = ggml_gelu_erf(ctx, ff);
        ff               = linear(ctx, ff, lw.fc2_w, lw.fc2_b);
        x                = ggml_add(ctx, x, ff);
    }

    x = layer_norm(ctx, x, model.out_ln_w, model.out_ln_b);
    x = linear(ctx, x, model.proj_w, model.proj_b);  // [192, T_in]

    // SubpixelUpsampler: Conv1d(in=192, out=1536, k=3, pad=1) + bias -> reshape [192, 8*T_in]
    ggml_tensor * up = linear(ctx, x, model.up_w1, model.up_b);  // center tap [1536, T_in]
    if (T_in > 1) {
        // Left tap (t-1): W0 @ x[:, 0..T_in-2] shifted right by 1 with leading zero_col
        ggml_tensor * x_left   = ggml_cont(ctx, ggml_view_2d(ctx, x, kHeadHidden, T_in - 1, x->nb[1], 0));
        ggml_tensor * l_proj   = ggml_mul_mat(ctx, model.up_w0, x_left);
        ggml_tensor * l_padded = ggml_concat(ctx, zero_col, l_proj, 1);
        up                     = ggml_add(ctx, up, l_padded);

        // Right tap (t+1): W2 @ x[:, 1..T_in-1] shifted left by 1 with trailing zero_col
        ggml_tensor * x_right  = ggml_cont(ctx, ggml_view_2d(ctx, x, kHeadHidden, T_in - 1, x->nb[1], x->nb[1]));
        ggml_tensor * r_proj   = ggml_mul_mat(ctx, model.up_w2, x_right);
        ggml_tensor * r_padded = ggml_concat(ctx, r_proj, zero_col, 1);
        up                     = ggml_add(ctx, up, r_padded);
    }

    // Reshape [1536, T_in] -> [192, 8 * T_in] (exact PyTorch .reshape(B, T*8, 192))
    ggml_tensor * up_seq = ggml_reshape_2d(ctx, ggml_cont(ctx, up), kHeadHidden, T_in * kSubsampling);

    // ClassificationHead: relu -> dense -> relu -> out_proj
    ggml_tensor * ch = ggml_relu(ctx, up_seq);
    ch               = linear(ctx, ch, model.cls_d_w, model.cls_d_b);
    ch               = ggml_relu(ctx, ch);
    ggml_tensor * lg = linear(ctx, ch, model.cls_o_w, model.cls_o_b);  // [8, 8 * T_in]
    ggml_set_output(lg);

    ggml_cgraph * gf = ggml_new_graph_custom(ctx, 4096, false);
    ggml_build_forward_expand(gf, lg);

    bool ok = ggml_backend_sched_alloc_graph(sched, gf);
    if (ok) {
        ggml_backend_tensor_set(inp, chunk_input_embeds.data(), 0, chunk_input_embeds.size() * sizeof(float));
        std::vector<int32_t> pos_host(static_cast<size_t>(T_in));
        std::iota(pos_host.begin(), pos_host.end(), 0);
        ggml_backend_tensor_set(pos, pos_host.data(), 0, pos_host.size() * sizeof(int32_t));
        if (T_in > 1) {
            std::vector<float> z(static_cast<size_t>(kHeadHidden * kSubsampling), 0.0f);
            ggml_backend_tensor_set(zero_col, z.data(), 0, z.size() * sizeof(float));
        }
        for (ggml_backend_t be : model.plan.scheduler_list) {
            if (ggml_backend_is_cpu(be)) {
                ggml_backend_cpu_set_n_threads(be, 1);
            }
        }
        ok = (ggml_backend_sched_graph_compute(sched, gf) == GGML_STATUS_SUCCESS);
        if (ok) {
            out_logits.resize(static_cast<size_t>(T_in) * kSubsampling * kNumSpeakers);
            ggml_backend_tensor_get(lg, out_logits.data(), 0, out_logits.size() * sizeof(float));
        }
    }

    ggml_free(ctx);
    return ok;
}

// ---------------------------------------------------------------------------
// Session (mirrors engine/diarization.py SpeakerSession streaming + offline)
// ---------------------------------------------------------------------------

struct NemotronSession {
    const NemotronModel * model = nullptr;
    ggml_backend_sched_t  sched = nullptr;
    bool                  live  = false;
    int                   chunk_length;
    int                   right_context;
    int                   mel_per_chunk;
    int                   mel_per_step;
    int                   samples_first_chunk;
    int                   samples_per_chunk;
    SpeakerCache          cache;

    std::vector<float>    buffer;
    int64_t               received     = 0;
    int64_t               mel_frame    = 0;
    int64_t               origin_frame = 0;

    // Last chunk outputs returned to caller
    std::vector<int64_t>            out_block_starts;
    std::vector<int32_t>            out_block_lengths;
    std::vector<float>              out_probs;  // concatenated [sum(lengths) * 8]

    NemotronSession(const NemotronModel * m, bool is_live)
        : model(m),
          live(is_live),
          chunk_length(is_live ? 9 : 340),
          right_context(is_live ? 4 : 40),
          mel_per_chunk((chunk_length + right_context) * kSubsampling),
          mel_per_step(chunk_length * kSubsampling),
          samples_first_chunk((mel_per_chunk - 1) * kHopLength + kWinLength / 2),
          samples_per_chunk(mel_per_chunk * kHopLength + kWinLength),
          cache(is_live) {}

    NemotronSession(const NemotronSession &)             = delete;
    NemotronSession & operator=(const NemotronSession &) = delete;

    ~NemotronSession() {
        if (sched != nullptr) {
            ggml_backend_sched_free(sched);
            sched = nullptr;
        }
    }

    bool ensure_sched() {
        if (sched != nullptr) return true;
        if (model == nullptr || model->plan.scheduler_list.empty()) return false;
        std::vector<ggml_backend_t> backends = model->plan.scheduler_list;
        sched = ggml_backend_sched_new(
            backends.data(), nullptr, static_cast<int>(backends.size()), 8192, false, true);
        return sched != nullptr;
    }

    static int64_t audio_chunk_start(int64_t frame_idx) {
        return frame_idx * kHopLength - kNfft / 2;
    }

    void embed_mel(const std::vector<float> & mel, int n_frames, std::vector<float> & out_embeds) const {
        const int T_enc = (n_frames + kSubsampling - 1) / kSubsampling;
        const int in_dim = kSubsampling * kNumMels;  // 1024
        std::vector<float> stacked(static_cast<size_t>(T_enc) * in_dim, 0.0f);
        std::memcpy(stacked.data(), mel.data(), static_cast<size_t>(n_frames) * kNumMels * sizeof(float));

        out_embeds.assign(static_cast<size_t>(T_enc) * kHiddenSize, 0.0f);
        const float * W = model->embed_w_host.data();  // [512, 1024]
        for (int t = 0; t < T_enc; ++t) {
            const float * s = stacked.data() + static_cast<size_t>(t) * in_dim;
            float *       y = out_embeds.data() + static_cast<size_t>(t) * kHiddenSize;
            for (int o = 0; o < kHiddenSize; ++o) {
                const float * w = W + static_cast<size_t>(o) * in_dim;
                float         acc = 0.0f;
                for (int i = 0; i < in_dim; ++i) {
                    acc += w[i] * s[i];
                }
                y[o] = acc;
            }
        }
    }

    bool infer_chunk(const float * audio, int n_samples, bool first, bool final_chunk) {
        std::vector<float> mel;
        const int          n_frames = model->mel.extract(audio, n_samples, /*center=*/first, /*is_last=*/final_chunk, mel);
        if (n_frames <= 0) {
            return true;
        }
        std::vector<float> chunk_embeds;
        embed_mel(mel, n_frames, chunk_embeds);
        const int num_embeds = static_cast<int>(chunk_embeds.size()) / kHiddenSize;
        const int lookahead  = final_chunk ? 0 : right_context;
        const int num_chunk  = num_embeds - lookahead;
        if (num_chunk < 1) {
            return true;
        }

        std::vector<float> cached;
        cache.get_cached_embeds(cached);
        const int cached_len = static_cast<int>(cached.size()) / kHiddenSize;
        const int T_in       = cached_len + num_embeds;

        std::vector<float> chunk_input(static_cast<size_t>(T_in) * kHiddenSize);
        if (cached_len > 0) {
            std::memcpy(chunk_input.data(), cached.data(), cached.size() * sizeof(float));
        }
        std::memcpy(chunk_input.data() + static_cast<size_t>(cached_len) * kHiddenSize,
                    chunk_embeds.data(), chunk_embeds.size() * sizeof(float));

        std::vector<float> logits;
        if (!ensure_sched() || !run_chunk_graph(*model, sched, chunk_input, T_in, logits)) {
            return false;
        }
        cache.update(chunk_input, logits, T_in, model->silence_embeds, num_chunk);

        const int start_lg   = cached_len * kSubsampling;
        const int raw_end    = start_lg + num_chunk * kSubsampling;
        const int valid_out  = std::min(raw_end - start_lg, n_frames);
        const size_t base    = out_probs.size();
        out_probs.resize(base + static_cast<size_t>(valid_out) * kNumSpeakers);
        for (int f = 0; f < valid_out; ++f) {
            const float * src = logits.data() + static_cast<size_t>(start_lg + f) * kNumSpeakers;
            float *       dst = out_probs.data() + base + static_cast<size_t>(f) * kNumSpeakers;
            for (int s = 0; s < kNumSpeakers; ++s) {
                dst[s] = 1.0f / (1.0f + std::exp(-src[s]));
            }
        }
        out_block_starts.push_back(origin_frame + mel_frame);
        out_block_lengths.push_back(valid_out);
        return true;
    }

    bool push(const float * pcm, int n_samples, int64_t offset, bool has_offset, bool final_chunk) {
        out_block_starts.clear();
        out_block_lengths.clear();
        out_probs.clear();

        const float * audio = pcm;
        int           len   = n_samples;
        if (has_offset) {
            if (offset > received) {
                buffer.clear();
                mel_frame    = 0;
                origin_frame = static_cast<int64_t>(std::llround(static_cast<double>(offset) / static_cast<double>(kHopLength)));
                received     = offset;
            }
            const int64_t skip = received - offset;
            if (skip >= len) {
                audio = nullptr;
                len   = 0;
            } else if (skip > 0) {
                audio += skip;
                len   -= static_cast<int>(skip);
            }
        }
        if (len > 0 && audio != nullptr) {
            received += len;
            buffer.insert(buffer.end(), audio, audio + len);
        }

        while (true) {
            const bool first = (mel_frame == 0);
            const int  size  = first ? samples_first_chunk : samples_per_chunk;
            if (static_cast<int>(buffer.size()) < size) {
                break;
            }
            if (!infer_chunk(buffer.data(), size, first, false)) {
                return false;
            }
            const int64_t next_frame = mel_frame + mel_per_step;
            const int64_t start      = first ? 0 : audio_chunk_start(mel_frame);
            const int64_t drop       = audio_chunk_start(next_frame) - start;
            if (drop > 0 && drop <= static_cast<int64_t>(buffer.size())) {
                buffer.erase(buffer.begin(), buffer.begin() + static_cast<ptrdiff_t>(drop));
            } else if (drop > static_cast<int64_t>(buffer.size())) {
                buffer.clear();
            }
            mel_frame = next_frame;
        }

        if (final_chunk && !buffer.empty()) {
            if (static_cast<int>(buffer.size()) < kNfft) {
                buffer.resize(kNfft, 0.0f);
            }
            if (!infer_chunk(buffer.data(), static_cast<int>(buffer.size()), mel_frame == 0, true)) {
                return false;
            }
            buffer.clear();
        }
        return true;
    }
};

// ---------------------------------------------------------------------------
// Loader from nemotron3/model.safetensors
// ---------------------------------------------------------------------------

bool upload_f32_as_f16(ggml_tensor * dst, const float * src, size_t n) {
    std::vector<ggml_fp16_t> tmp(n);
    ggml_fp32_to_fp16_row(src, tmp.data(), static_cast<int64_t>(n));
    ggml_backend_tensor_set(dst, tmp.data(), 0, n * sizeof(ggml_fp16_t));
    return true;
}

std::unique_ptr<NemotronModel> load_model(const char * safetensors_path, bool use_metal) {
    std::ifstream ifs(safetensors_path, std::ios::binary);
    if (!ifs) {
        return nullptr;
    }
    uint64_t header_len = 0;
    ifs.read(reinterpret_cast<char *>(&header_len), 8);
    if (!ifs || header_len == 0 || header_len > (64ULL << 20)) {
        return nullptr;
    }
    std::string header_json(static_cast<size_t>(header_len), '\0');
    ifs.read(header_json.data(), static_cast<std::streamsize>(header_len));
    if (!ifs) return nullptr;

    std::map<std::string, TensorSpan> spans;
    if (!parse_safetensors_header(header_json, spans)) {
        return nullptr;
    }
    const uint64_t data_base = 8 + header_len;

    auto model = std::make_unique<NemotronModel>();
    const transcribe_backend_request req = use_metal ? TRANSCRIBE_BACKEND_METAL : TRANSCRIBE_BACKEND_CPU;
    if (transcribe::load_common::init_backends(req, nullptr, "nemotron3", model->plan) != TRANSCRIBE_OK ||
        model->plan.primary == nullptr) {
        if (!use_metal ||
            transcribe::load_common::init_backends(TRANSCRIBE_BACKEND_CPU, nullptr, "nemotron3", model->plan) !=
                TRANSCRIBE_OK) {
            return nullptr;
        }
    }
    model->device_name = ggml_backend_name(model->plan.primary);

    // Allocate metadata context for ~420 tensors (no_alloc = true)
    const size_t     meta_mem = ggml_tensor_overhead() * 512;
    ggml_init_params gp{ meta_mem, nullptr, true };
    model->ctx_weights = ggml_init(gp);
    if (model->ctx_weights == nullptr) return nullptr;

    ggml_context * ctx = model->ctx_weights;
    model->in_ln_w  = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
    model->in_ln_b  = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
    for (int l = 0; l < kNumLayers; ++l) {
        LayerWeights & lw = model->layers[l];
        lw.ln1_w = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
        lw.ln1_b = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
        lw.q_w   = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHiddenSize, kHiddenSize);
        lw.k_w   = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHiddenSize, kHiddenSize);
        lw.v_w   = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHiddenSize, kHiddenSize);
        lw.o_w   = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHiddenSize, kHiddenSize);
        lw.o_b   = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
        lw.ln2_w = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
        lw.ln2_b = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
        lw.fc1_w = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHiddenSize, kFfnDim);
        lw.fc1_b = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kFfnDim);
        lw.fc2_w = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kFfnDim, kHiddenSize);
        lw.fc2_b = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
    }
    model->out_ln_w = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
    model->out_ln_b = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHiddenSize);
    model->proj_w   = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHiddenSize, kHeadHidden);
    model->proj_b   = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHeadHidden);
    model->up_w0    = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHeadHidden, kHeadHidden * kSubsampling);
    model->up_w1    = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHeadHidden, kHeadHidden * kSubsampling);
    model->up_w2    = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHeadHidden, kHeadHidden * kSubsampling);
    model->up_b     = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHeadHidden * kSubsampling);
    model->cls_d_w  = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHeadHidden, kHeadHidden);
    model->cls_d_b  = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kHeadHidden);
    model->cls_o_w  = ggml_new_tensor_2d(ctx, GGML_TYPE_F16, kHeadHidden, kNumSpeakers);
    model->cls_o_b  = ggml_new_tensor_1d(ctx, GGML_TYPE_F32, kNumSpeakers);

    model->buf_weights = ggml_backend_alloc_ctx_tensors(ctx, model->plan.primary);
    if (model->buf_weights == nullptr) return nullptr;

    std::vector<float> scratch;
    auto read_f32 = [&](const std::string & name, size_t expected_elems) -> bool {
        auto it = spans.find(name);
        if (it == spans.end() || it->second.dtype != "F32") return false;
        const size_t nbytes = static_cast<size_t>(it->second.end - it->second.begin);
        if (nbytes != expected_elems * sizeof(float)) return false;
        scratch.resize(expected_elems);
        ifs.seekg(static_cast<std::streamoff>(data_base + it->second.begin), std::ios::beg);
        ifs.read(reinterpret_cast<char *>(scratch.data()), static_cast<std::streamsize>(nbytes));
        return static_cast<bool>(ifs);
    };
    auto upload = [&](const std::string & name, ggml_tensor * dst) -> bool {
        const size_t n = static_cast<size_t>(ggml_nelements(dst));
        if (!read_f32(name, n)) return false;
        if (dst->type == GGML_TYPE_F16) {
            return upload_f32_as_f16(dst, scratch.data(), n);
        }
        ggml_backend_tensor_set(dst, scratch.data(), 0, n * sizeof(float));
        return true;
    };

    if (!read_f32("model.audio_tower.embedder.projection.weight", static_cast<size_t>(kHiddenSize) * 1024)) return nullptr;
    model->embed_w_host = scratch;
    if (!upload("model.audio_tower.input_layer_norm.weight", model->in_ln_w)) return nullptr;
    if (!upload("model.audio_tower.input_layer_norm.bias", model->in_ln_b)) return nullptr;
    for (int l = 0; l < kNumLayers; ++l) {
        const std::string pfx = "model.audio_tower.layers." + std::to_string(l) + ".";
        LayerWeights &    lw  = model->layers[l];
        if (!upload(pfx + "layer_norm1.weight", lw.ln1_w) ||
            !upload(pfx + "layer_norm1.bias", lw.ln1_b) ||
            !upload(pfx + "self_attn.q_proj.weight", lw.q_w) ||
            !upload(pfx + "self_attn.k_proj.weight", lw.k_w) ||
            !upload(pfx + "self_attn.v_proj.weight", lw.v_w) ||
            !upload(pfx + "self_attn.o_proj.weight", lw.o_w) ||
            !upload(pfx + "self_attn.o_proj.bias", lw.o_b) ||
            !upload(pfx + "layer_norm2.weight", lw.ln2_w) ||
            !upload(pfx + "layer_norm2.bias", lw.ln2_b) ||
            !upload(pfx + "mlp.fc1.weight", lw.fc1_w) ||
            !upload(pfx + "mlp.fc1.bias", lw.fc1_b) ||
            !upload(pfx + "mlp.fc2.weight", lw.fc2_w) ||
            !upload(pfx + "mlp.fc2.bias", lw.fc2_b)) {
            return nullptr;
        }
    }
    if (!upload("model.audio_tower.layer_norm.weight", model->out_ln_w) ||
        !upload("model.audio_tower.layer_norm.bias", model->out_ln_b) ||
        !upload("model.proj.weight", model->proj_w) ||
        !upload("model.proj.bias", model->proj_b) ||
        !upload("model.upsampler.conv.bias", model->up_b) ||
        !upload("classifier.dense.weight", model->cls_d_w) ||
        !upload("classifier.dense.bias", model->cls_d_b) ||
        !upload("classifier.out_proj.weight", model->cls_o_w) ||
        !upload("classifier.out_proj.bias", model->cls_o_b)) {
        return nullptr;
    }

    // Split model.upsampler.conv.weight [1536, 192, 3] into three [1536, 192] tap matrices.
    const size_t out_ch = kHeadHidden * kSubsampling;
    const size_t in_ch  = kHeadHidden;
    if (!read_f32("model.upsampler.conv.weight", out_ch * in_ch * 3)) return nullptr;
    std::vector<float> tap0(out_ch * in_ch), tap1(out_ch * in_ch), tap2(out_ch * in_ch);
    for (size_t o = 0; o < out_ch; ++o) {
        for (size_t i = 0; i < in_ch; ++i) {
            const size_t base   = (o * in_ch + i) * 3;
            tap0[o * in_ch + i] = scratch[base + 0];
            tap1[o * in_ch + i] = scratch[base + 1];
            tap2[o * in_ch + i] = scratch[base + 2];
        }
    }
    upload_f32_as_f16(model->up_w0, tap0.data(), tap0.size());
    upload_f32_as_f16(model->up_w1, tap1.data(), tap1.size());
    upload_f32_as_f16(model->up_w2, tap2.data(), tap2.size());

    if (!read_f32("silence_embeds", kHiddenSize)) return nullptr;
    model->silence_embeds = scratch;

    return model;
}

}  // namespace
}  // namespace jaro::nemotron3

// ---------------------------------------------------------------------------
// Public C ABI exported from libtranscribe.a
// ---------------------------------------------------------------------------

struct jaro_nemotron_model {
    std::unique_ptr<jaro::nemotron3::NemotronModel> impl;
};

struct jaro_nemotron_session {
    std::unique_ptr<jaro::nemotron3::NemotronSession> impl;
};

extern "C" {

TRANSCRIBE_API jaro_nemotron_model * jaro_nemotron_load(const char * safetensors_path, bool use_metal) {
    if (safetensors_path == nullptr || safetensors_path[0] == '\0') {
        return nullptr;
    }
    try {
        auto impl = jaro::nemotron3::load_model(safetensors_path, use_metal);
        if (!impl) return nullptr;
        auto * handle = new jaro_nemotron_model{ std::move(impl) };
        return handle;
    } catch (...) {
        return nullptr;
    }
}

TRANSCRIBE_API const char * jaro_nemotron_device_name(const jaro_nemotron_model * model) {
    return (model && model->impl) ? model->impl->device_name.c_str() : "";
}

TRANSCRIBE_API void jaro_nemotron_free(jaro_nemotron_model * model) {
    delete model;
}

TRANSCRIBE_API jaro_nemotron_session * jaro_nemotron_session_new(const jaro_nemotron_model * model, bool live) {
    if (!model || !model->impl) return nullptr;
    try {
        return new jaro_nemotron_session{
            std::make_unique<jaro::nemotron3::NemotronSession>(model->impl.get(), live)
        };
    } catch (...) {
        return nullptr;
    }
}

TRANSCRIBE_API void jaro_nemotron_session_free(jaro_nemotron_session * session) {
    delete session;
}

TRANSCRIBE_API bool jaro_nemotron_session_push(jaro_nemotron_session * session,
                                               const float *           pcm,
                                               int32_t                 n_samples,
                                               int64_t                 offset,
                                               bool                    has_offset,
                                               bool                    final_chunk) {
    if (!session || !session->impl) return false;
    try {
        return session->impl->push(pcm, n_samples, offset, has_offset, final_chunk);
    } catch (...) {
        return false;
    }
}

TRANSCRIBE_API int32_t jaro_nemotron_session_n_blocks(const jaro_nemotron_session * session) {
    if (!session || !session->impl) return 0;
    return static_cast<int32_t>(session->impl->out_block_starts.size());
}

TRANSCRIBE_API const int64_t * jaro_nemotron_session_block_starts(const jaro_nemotron_session * session) {
    if (!session || !session->impl || session->impl->out_block_starts.empty()) return nullptr;
    return session->impl->out_block_starts.data();
}

TRANSCRIBE_API const int32_t * jaro_nemotron_session_block_lengths(const jaro_nemotron_session * session) {
    if (!session || !session->impl || session->impl->out_block_lengths.empty()) return nullptr;
    return session->impl->out_block_lengths.data();
}

TRANSCRIBE_API const float * jaro_nemotron_session_probs(const jaro_nemotron_session * session,
                                                         int32_t *                     out_total_frames) {
    if (out_total_frames != nullptr) *out_total_frames = 0;
    if (!session || !session->impl || session->impl->out_probs.empty()) return nullptr;
    if (out_total_frames != nullptr) {
        *out_total_frames = static_cast<int32_t>(session->impl->out_probs.size() / jaro::nemotron3::kNumSpeakers);
    }
    return session->impl->out_probs.data();
}

}  // extern "C"
