package main

import (
	"sync"
	"time"

	"golang.org/x/time/rate"
)

const (
	maxBuckets = 100_000
	bucketIdle = 10 * time.Minute
)

// limiter is a token bucket per key. It lives in this process, so with N
// adapter instances a client can get up to N times the configured rate.
type limiter struct {
	mu      sync.Mutex
	buckets map[string]*bucket
	limit   rate.Limit
	burst   int
	swept   time.Time
}

type bucket struct {
	tokens *rate.Limiter
	used   time.Time
}

func newLimiter(perSecond float64, burst int) *limiter {
	return &limiter{buckets: map[string]*bucket{}, limit: rate.Limit(perSecond), burst: burst}
}

func (l *limiter) allow(key string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	if now.Sub(l.swept) > time.Minute {
		for k, b := range l.buckets {
			if now.Sub(b.used) > bucketIdle {
				delete(l.buckets, k)
			}
		}
		l.swept = now
	}
	b := l.buckets[key]
	if b == nil {
		if len(l.buckets) >= maxBuckets {
			return false // bounded memory matters more than a newcomer under attack
		}
		b = &bucket{tokens: rate.NewLimiter(l.limit, l.burst)}
		l.buckets[key] = b
	}
	b.used = now
	return b.tokens.AllowN(now, 1)
}
