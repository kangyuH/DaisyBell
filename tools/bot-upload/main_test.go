package main

import (
	"context"
	"fmt"
	"github.com/larksuite/cli/extension/transport"
	"io"
	"net/http"
	"strings"
	"testing"
)

func TestBoundStream(t *testing.T) {
	r, _ := http.NewRequest("POST", "https://open.feishu.cn"+endpoint, strings.NewReader("{}"))
	r.Header.Set("Authorization", "Bearer example")
	rd, wr := io.Pipe()
	defer rd.Close()
	defer wr.Close()
	boundary := strings.Repeat("a", 48)
	u := &uploader{input: rd, length: 8, boundary: boundary}
	var provider transport.Provider = u
	hook := provider.ResolveInterceptor(context.Background()).(transport.AbortableInterceptor)
	post, err := hook.PreRoundTripE(r)
	if err != nil || r.GetBody != nil || r.ContentLength != 8 || r.Header.Get("Authorization") != "Bearer example" ||
		r.Header.Get("Content-Type") != "multipart/form-data; boundary="+boundary {
		t.Fatal("invalid request")
	}
	go fmt.Fprint(wr, "abc")
	buf := make([]byte, 3)
	if _, err := io.ReadFull(r.Body, buf); err != nil || string(buf) != "abc" {
		t.Fatal("first block")
	}
	go fmt.Fprint(wr, "defghij")
	if b, _ := io.ReadAll(r.Body); string(b) != "defgh" {
		t.Fatal("length")
	}
	post(&http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader("{}"))}, nil)
	if u.status != 200 || string(u.result) != "{}" {
		t.Fatal("response")
	}
	if _, err = hook.PreRoundTripE(r); err == nil {
		t.Fatal("replayed upload")
	}
}
func TestOriginAndResponseLimits(t *testing.T) {
	u := &uploader{input: strings.NewReader("ok"), length: 2}
	for _, url := range []string{"https://example.invalid" + endpoint, "http://open.feishu.cn" + endpoint} {
		req, _ := http.NewRequest("POST", url, nil)
		if _, err := u.PreRoundTripE(req); err == nil {
			t.Fatal(url)
		}
	}
	r, _ := http.NewRequest("POST", "https://open.feishu.cn"+endpoint, nil)
	post, err := u.PreRoundTripE(r)
	if err != nil {
		t.Fatal(err)
	}
	post(&http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(strings.Repeat("x", maxResponse+1)))}, nil)
	if len(u.result) > 0 {
		t.Fatal("response was too large")
	}
	other, _ := http.NewRequest("GET", "https://open.feishu.cn/other", nil)
	if _, err := u.PreRoundTripE(other); err == nil {
		t.Fatal("followed a redirect")
	}
}
