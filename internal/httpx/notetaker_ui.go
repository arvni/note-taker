package httpx

import (
	"log"
	"net/http"
	"net/http/httputil"
	"net/url"
	"strings"

	"github.com/arvinizadi/fathom/internal/rbac"
)

// notetakerUIPrefix is the public path the in-house notetaker's review UI is
// mounted under. fathom authenticates the request, injects the reviewer's
// email, and reverse-proxies to the notetaker, stripping this prefix so the
// notetaker sees its own routes ("/", "/meetings/...") at the root. The
// notetaker's pages build links with the same prefix (MEETINGS_UI_PREFIX).
const notetakerUIPrefix = "/notetaker"

// NotetakerUIHandler exposes the notetaker's review pages (list, per-meeting
// transcript/notes/files/audio/history, and the "request to join" action)
// behind the fathom login. The notetaker itself has no auth of its own; it is
// only reachable on the Docker network, so every public request passes through
// here. Reads need ViewOrgStatus; writes (join, send, edit) need ManagePolicies.
type NotetakerUIHandler struct {
	proxy  *httputil.ReverseProxy
	auth   *AuthMiddleware
	header string // header set to the signed-in user's email (e.g. X-Forwarded-Email)
}

// NewNotetakerUIHandler returns nil when no notetaker URL is configured, so the
// caller can skip registration (the UI simply is not exposed).
func NewNotetakerUIHandler(notetakerURL, reviewerHeader string, auth *AuthMiddleware) *NotetakerUIHandler {
	if notetakerURL == "" {
		return nil
	}
	target, err := url.Parse(notetakerURL)
	if err != nil || target.Host == "" {
		log.Printf("notetaker UI: bad NOTETAKER_URL %q: %v", notetakerURL, err)
		return nil
	}
	if reviewerHeader == "" {
		reviewerHeader = "X-Forwarded-Email"
	}
	h := &NotetakerUIHandler{auth: auth, header: reviewerHeader}
	proxy := httputil.NewSingleHostReverseProxy(target)
	base := proxy.Director
	proxy.Director = func(req *http.Request) {
		publicHost := req.Host // keep the public host for the notetaker's same-origin check
		base(req)              // rewrites scheme/host to the notetaker
		req.Host = publicHost
		req.URL.Path = strings.TrimPrefix(req.URL.Path, notetakerUIPrefix)
		if req.URL.Path == "" {
			req.URL.Path = "/"
		}
		// The reviewer's identity is set by us, never trusted from the client.
		req.Header.Del(h.header)
		if p, ok := PrincipalFrom(req); ok && p != nil && p.Email != "" {
			req.Header.Set(h.header, p.Email)
		}
	}
	proxy.ErrorHandler = func(w http.ResponseWriter, _ *http.Request, err error) {
		log.Printf("notetaker UI proxy: %v", err)
		http.Error(w, "the notetaker is not reachable right now", http.StatusBadGateway)
	}
	h.proxy = proxy
	return h
}

func (h *NotetakerUIHandler) Register(mux *http.ServeMux) {
	if h == nil {
		return
	}
	serve := func(w http.ResponseWriter, r *http.Request) { h.proxy.ServeHTTP(w, r) }
	mux.HandleFunc("GET "+notetakerUIPrefix+"/{rest...}", h.auth.RequirePerm(rbac.ViewOrgStatus, serve))
	// POST uses RequirePermNoCSRF: the notetaker's own forms cannot carry
	// fathom's CSRF token, and the notetaker enforces origin-based CSRF itself.
	mux.HandleFunc("POST "+notetakerUIPrefix+"/{rest...}", h.auth.RequirePermNoCSRF(rbac.ManagePolicies, serve))
	mux.HandleFunc("GET "+notetakerUIPrefix, h.auth.RequirePerm(rbac.ViewOrgStatus, func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, notetakerUIPrefix+"/", http.StatusMovedPermanently)
	}))
}
