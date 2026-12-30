import { Button as e, Card as t, Checkbox as n, ConfirmDialog as r, CopyField as i, Dialog as a, EmptyState as o, ErrorState as s, Field as c, ScrollRegion as l, Skeleton as u, TBody as d, TD as f, TH as p, THead as m, TR as h, Table as g, TextInput as _, coversAnyRoute as ee, errorMessage as v, isFullProjection as y, useApi as te, useCanWrite as ne, useCapabilities as b } from "@tai42/studio-sdk";
import * as x from "react";
import { useState as S } from "react";
import { jsx as C, jsxs as w } from "react/jsx-runtime";
// studio-src/mount-base.ts
var re = null;
function ie(e) {
	re = e;
}
function ae() {
	return re;
}
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/IsRestoringProvider.js
var oe = x.createContext(!1), se = () => x.useContext(oe);
oe.Provider;
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/QueryClientProvider.js
var ce = x.createContext(void 0), le = (e) => {
	let t = x.useContext(ce);
	if (e) return e;
	if (!t) throw Error("No QueryClient set, use QueryClientProvider to set one");
	return t;
}, ue = ({ client: e, children: t }) => (x.useEffect(() => (e.mount(), () => {
	e.unmount();
}), [e]), /* @__PURE__ */ C(ce.Provider, {
	value: e,
	children: t
}));
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/QueryErrorResetBoundary.js
function de() {
	let e = !1;
	return {
		clearReset: () => {
			e = !1;
		},
		reset: () => {
			e = !0;
		},
		isReset: () => e
	};
}
var fe = x.createContext(de()), pe = () => x.useContext(fe), me = class {
	constructor() {
		this.listeners = /* @__PURE__ */ new Set(), this.subscribe = this.subscribe.bind(this);
	}
	subscribe(e) {
		return this.listeners.add(e), this.onSubscribe(), () => {
			this.listeners.delete(e), this.onUnsubscribe();
		};
	}
	hasListeners() {
		return this.listeners.size > 0;
	}
	onSubscribe() {}
	onUnsubscribe() {}
}, he = new class extends me {
	#e;
	#t;
	#n;
	constructor() {
		super(), this.#n = (e) => {
			if (typeof window < "u" && window.addEventListener) {
				let t = () => e();
				return window.addEventListener("visibilitychange", t, !1), () => {
					window.removeEventListener("visibilitychange", t);
				};
			}
		};
	}
	onSubscribe() {
		this.#t || this.setEventListener(this.#n);
	}
	onUnsubscribe() {
		this.hasListeners() || (this.#t?.(), this.#t = void 0);
	}
	setEventListener(e) {
		this.#n = e, this.#t?.(), this.#t = e((e) => {
			typeof e == "boolean" ? this.setFocused(e) : this.onFocus();
		});
	}
	setFocused(e) {
		this.#e !== e && (this.#e = e, this.onFocus());
	}
	onFocus() {
		let e = this.isFocused();
		this.listeners.forEach((t) => {
			t(e);
		});
	}
	isFocused() {
		return typeof this.#e == "boolean" ? this.#e : globalThis.document?.visibilityState !== "hidden";
	}
}(), ge = {
	setTimeout: (e, t) => setTimeout(e, t),
	clearTimeout: (e) => clearTimeout(e),
	setInterval: (e, t) => setInterval(e, t),
	clearInterval: (e) => clearInterval(e)
}, T = new class {
	#e = ge;
	setTimeoutProvider(e) {
		this.#e = e;
	}
	setTimeout(e, t) {
		return this.#e.setTimeout(e, t);
	}
	clearTimeout(e) {
		this.#e.clearTimeout(e);
	}
	setInterval(e, t) {
		return this.#e.setInterval(e, t);
	}
	clearInterval(e) {
		this.#e.clearInterval(e);
	}
}();
function _e(e) {
	setTimeout(e, 0);
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/utils.js
var ve = typeof window > "u" || "Deno" in globalThis;
function E() {}
function ye(e, t) {
	return typeof e == "function" ? e(t) : e;
}
function be(e) {
	return typeof e == "number" && e >= 0 && e !== 1e400;
}
function xe(e, t) {
	return Math.max(e + (t || 0) - Date.now(), 0);
}
function D(e, t) {
	return typeof e == "function" ? e(t) : e;
}
function Se(e, t) {
	let { type: n = "all", exact: r, fetchStatus: i, predicate: a, queryKey: o, stale: s } = e;
	if (o) {
		if (r) {
			if (t.queryHash !== we(o, t.options)) return !1;
		} else if (!Te(t.queryKey, o)) return !1;
	}
	if (n !== "all") {
		let e = t.isActive();
		if (n === "active" && !e || n === "inactive" && e) return !1;
	}
	return !(typeof s == "boolean" && t.isStale() !== s || i && i !== t.state.fetchStatus || a && !a(t));
}
function Ce(e, t) {
	let { exact: n, status: r, predicate: i, mutationKey: a } = e;
	if (a) {
		if (!t.options.mutationKey) return !1;
		if (n) {
			if (O(t.options.mutationKey) !== O(a)) return !1;
		} else if (!Te(t.options.mutationKey, a)) return !1;
	}
	return !(r && t.state.status !== r || i && !i(t));
}
function we(e, t) {
	return (t?.queryKeyHashFn || O)(e);
}
function O(e) {
	return JSON.stringify(e, (e, t) => Ae(t) ? Object.keys(t).sort().reduce((e, n) => (e[n] = t[n], e), {}) : t);
}
function Te(e, t) {
	if (e === t) return !0;
	if (typeof e != typeof t) return !1;
	if (e && t && typeof e == "object" && typeof t == "object") {
		if (Array.isArray(e) !== Array.isArray(t)) return !1;
		if (Array.isArray(e) && Array.isArray(t)) {
			if (t.length > e.length) return !1;
			for (let n = 0; n < t.length; n++) if (!Te(e[n], t[n])) return !1;
			return !0;
		}
		let n = Object.keys(t);
		for (let r of n) if (!Te(e[r], t[r])) return !1;
		return !0;
	}
	return !1;
}
var Ee = Object.prototype.hasOwnProperty;
function De(e, t, n = 0) {
	if (e === t) return e;
	if (n > 500) return t;
	let r = ke(e) && ke(t);
	if (!r && !(Ae(e) && Ae(t))) return t;
	let i = (r ? e : Object.keys(e)).length, a = r ? t : Object.keys(t), o = a.length, s = r ? Array(o) : {}, c = 0;
	for (let l = 0; l < o; l++) {
		let o = r ? l : a[l], u = e[o], d = t[o];
		if (u === d) {
			s[o] = u, (r ? l < i : Ee.call(e, o)) && c++;
			continue;
		}
		if (u === null || d === null || typeof u != "object" || typeof d != "object") {
			s[o] = d;
			continue;
		}
		let f = De(u, d, n + 1);
		s[o] = f, f === u && c++;
	}
	return i === o && c === i ? e : s;
}
function Oe(e, t) {
	if (!t || Object.keys(e).length !== Object.keys(t).length) return !1;
	for (let n of Object.keys(e)) if (!Ee.call(t, n) || e[n] !== t[n]) return !1;
	return !0;
}
function ke(e) {
	return Array.isArray(e) && e.length === Object.keys(e).length;
}
function Ae(e) {
	if (!je(e)) return !1;
	let t = Object.getPrototypeOf(e), n = t?.constructor;
	if (n === void 0) return !0;
	if (typeof n != "function") return !1;
	let r = n.prototype;
	return !(!je(r) || !r.hasOwnProperty("isPrototypeOf") || t !== Object.prototype);
}
function je(e) {
	return Object.prototype.toString.call(e) === "[object Object]";
}
function Me(e) {
	return new Promise((t) => {
		T.setTimeout(t, e);
	});
}
function Ne(e, t, n) {
	return typeof n.structuralSharing == "function" ? n.structuralSharing(e, t) : n.structuralSharing === !1 ? t : De(e, t);
}
function Pe(e, t, n, r) {
	let i = r ? [t, ...e] : [...e, t];
	return n && i.length > n ? r ? i.slice(0, n) : i.slice(-n) : i;
}
var Fe = Symbol();
function Ie(e, t) {
	return !e.queryFn && t?.initialPromise ? () => t.initialPromise : !e.queryFn || e.queryFn === Fe ? () => Promise.reject(/* @__PURE__ */ Error(`Missing queryFn: '${e.queryHash}'`)) : e.queryFn;
}
function Le(e, t) {
	return typeof e == "function" ? e(...t) : !!e;
}
var Re = Symbol();
function ze(e, t, n, r) {
	let i = !1, a;
	return Object.defineProperties(e, {
		[Re]: { value: r },
		signal: {
			enumerable: !0,
			get: () => (a ??= t(), i || (i = !0, a.aborted ? n() : a.addEventListener("abort", n, { once: !0 })), a)
		}
	}), e;
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/environmentManager.js
var Be = () => ve, Ve = () => Be();
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/infiniteQueryBehavior.js
function He(e) {
	return { onFetch: (t, n) => {
		let r = t.options, i = t.fetchOptions?.meta?.fetchMore?.direction, a = t.state.data?.pages || [], o = t.state.data?.pageParams || [], s = {
			pages: [],
			pageParams: []
		}, c = 0, l = async () => {
			let n = !1, l = t, u = (e) => {
				ze(e, () => t.signal, () => n = !0, l[Re]);
			}, d = Ie(t.options, t.fetchOptions), f = async (e, r, i) => {
				if (n) return Promise.reject(t.signal.reason);
				if (r == null && e.pages.length) return Promise.resolve(e);
				let a = (() => {
					let e = {
						client: t.client,
						queryKey: t.queryKey,
						pageParam: r,
						direction: i ? "backward" : "forward",
						meta: t.options.meta
					};
					return u(e), e;
				})(), o = await d(a), { maxPages: s } = t.options;
				return {
					pages: Pe(e.pages, o, s, i),
					pageParams: Pe(e.pageParams, r, s, i)
				};
			};
			if (i && a.length) {
				let e = i === "backward", t = e ? We : Ue, n = {
					pages: a,
					pageParams: o
				};
				s = await f(n, t(r, n), e);
			} else {
				let t = e ?? a.length;
				do {
					let e = c === 0 ? o[0] === void 0 ? r.initialPageParam : o[0] : Ue(r, s);
					if (c > 0 && e == null) break;
					s = await f(s, e), c++;
				} while (c < t);
			}
			return s;
		};
		t.fetchFn = t.options.persister ? () => t.options.persister?.(l, {
			client: t.client,
			queryKey: t.queryKey,
			meta: t.options.meta,
			signal: t.signal
		}, n) : l;
	} };
}
function Ue(e, { pages: t, pageParams: n }) {
	let r = t.length - 1;
	return t.length > 0 ? e.getNextPageParam(t[r], t, n[r], n) : void 0;
}
function We(e, { pages: t, pageParams: n }) {
	return t.length > 0 ? e.getPreviousPageParam?.(t[0], t, n[0], n) : void 0;
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/notifyManager.js
var Ge = _e;
function Ke() {
	let e = [], t = 0, n = (e) => {
		e();
	}, r = (e) => {
		e();
	}, i = Ge, a = (r) => {
		t ? e.push(r) : i(() => {
			n(r);
		});
	}, o = () => {
		let t = e;
		e = [], t.length && i(() => {
			r(() => {
				t.forEach((e) => {
					n(e);
				});
			});
		});
	};
	return {
		batch: (e) => {
			let n;
			t++;
			try {
				n = e();
			} finally {
				t--, t || o();
			}
			return n;
		},
		batchCalls: (e) => (...t) => {
			a(() => {
				e(...t);
			});
		},
		schedule: a,
		setNotifyFunction: (e) => {
			n = e;
		},
		setBatchNotifyFunction: (e) => {
			r = e;
		},
		setScheduler: (e) => {
			i = e;
		}
	};
}
var k = Ke(), qe = class {
	#e;
	destroy() {
		this.clearGcTimeout();
	}
	scheduleGc() {
		this.clearGcTimeout(), be(this.gcTime) && (this.#e = T.setTimeout(() => {
			this.optionalRemove();
		}, this.gcTime));
	}
	updateGcTime(e) {
		this.gcTime = Math.max(this.gcTime || 0, e ?? (Ve() ? 1e400 : 3e5));
	}
	clearGcTimeout() {
		this.#e !== void 0 && (T.clearTimeout(this.#e), this.#e = void 0);
	}
}, Je = new class extends me {
	#e = !0;
	#t;
	#n;
	constructor() {
		super(), this.#n = (e) => {
			if (typeof window < "u" && window.addEventListener) {
				let t = () => e(!0), n = () => e(!1);
				return window.addEventListener("online", t, !1), window.addEventListener("offline", n, !1), () => {
					window.removeEventListener("online", t), window.removeEventListener("offline", n);
				};
			}
		};
	}
	onSubscribe() {
		this.#t || this.setEventListener(this.#n);
	}
	onUnsubscribe() {
		this.hasListeners() || (this.#t?.(), this.#t = void 0);
	}
	setEventListener(e) {
		this.#n = e, this.#t?.(), this.#t = e(this.setOnline.bind(this));
	}
	setOnline(e) {
		this.#e !== e && (this.#e = e, this.listeners.forEach((t) => {
			t(e);
		}));
	}
	isOnline() {
		return this.#e;
	}
}();
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/retryer.js
function Ye(e) {
	return Math.min(1e3 * 2 ** e, 3e4);
}
function Xe(e) {
	return (e ?? "online") !== "online" || Je.isOnline();
}
var Ze = class extends Error {
	constructor(e) {
		super("CancelledError"), this.revert = e?.revert, this.silent = e?.silent;
	}
};
function Qe(e) {
	let t = !1, n = 0, r, i = "pending", a, o, s = new Promise((e, t) => {
		a = e, o = t;
	});
	s.catch(E);
	let c = () => i !== "pending", l = (t) => {
		if (!c()) {
			let n = new Ze(t);
			h(n), e.onCancel?.(n);
		}
	}, u = () => {
		t = !0;
	}, d = () => {
		t = !1;
	}, f = () => he.isFocused() && (e.networkMode === "always" || Je.isOnline()) && e.canRun(), p = () => Xe(e.networkMode) && e.canRun(), m = (e) => {
		c() || (r?.(), i = "resolved", a(e));
	}, h = (e) => {
		c() || (r?.(), i = "rejected", o(e));
	}, g = (t) => new Promise((n) => {
		r = (e) => {
			(c() || t()) && n(e);
		}, e.onPause?.();
	}).then(() => {
		r = void 0, c() || e.onContinue?.();
	}), _ = () => {
		if (c()) return;
		let r, i = n === 0 ? e.initialPromise : void 0;
		try {
			r = i ?? e.fn();
		} catch (e) {
			r = Promise.reject(e);
		}
		Promise.resolve(r).then(m).catch((r) => {
			if (c()) return;
			let i = e.retry ?? (Ve() ? 0 : 3), a = e.retryDelay ?? Ye, o = typeof a == "function" ? a(n, r) : a, s = i === !0 || typeof i == "number" && n < i || typeof i == "function" && i(n, r);
			t || !s ? h(r) : (n++, e.onFail?.(n, r), Me(o).then(() => c() || f() ? void 0 : g(f)).then(() => {
				t ? h(r) : _();
			}));
		});
	};
	return {
		promise: s,
		status: () => i,
		cancel: l,
		continue: () => (r?.(), s),
		cancelRetry: u,
		continueRetry: d,
		canStart: p,
		start: () => (p() ? _() : g(p).then(_), s)
	};
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/query.js
var $e = class extends qe {
	#e;
	#t;
	#n;
	#r;
	#i;
	#a;
	#o;
	#s;
	#c;
	constructor(e) {
		super(), this.#c = !1, this.#s = e.defaultOptions, this.setOptions(e.options), this.observers = [], this.#i = e.client, this.#r = this.#i.getQueryCache(), this.queryKey = e.queryKey, this.queryHash = e.queryHash, this.#t = nt(this.options), this.state = e.state ?? this.#t, this.scheduleGc();
	}
	get meta() {
		return this.options.meta;
	}
	get queryType() {
		return this.#e;
	}
	get promise() {
		return this.#a?.promise;
	}
	setOptions(e) {
		if (this.options = {
			...this.#s,
			...e
		}, e?._type && (this.#e = e._type), this.updateGcTime(this.options.gcTime), this.state && this.state.data === void 0) {
			let e = nt(this.options);
			e.data !== void 0 && (this.setState(tt(e.data, e.dataUpdatedAt)), this.#t = e);
		}
	}
	optionalRemove() {
		!this.observers.length && this.state.fetchStatus === "idle" && this.#r.remove(this);
	}
	setData(e, t) {
		let n = Ne(this.state.data, e, this.options);
		return this.#u({
			data: n,
			type: "success",
			dataUpdatedAt: t?.updatedAt,
			manual: t?.manual
		}), n;
	}
	setState(e) {
		this.#u({
			type: "setState",
			state: e
		});
	}
	cancel(e) {
		let t = this.#a?.promise;
		return this.#a?.cancel(e), t ? t.then(E).catch(E) : Promise.resolve();
	}
	destroy() {
		this.cancel({ silent: !0 }), super.destroy();
	}
	get resetState() {
		return this.#t;
	}
	reset() {
		this.destroy(), this.setState(this.resetState);
	}
	isActive() {
		return this.observers.some((e) => D(e.options.enabled, this) !== !1);
	}
	isDisabled() {
		return this.getObserversCount() > 0 ? !this.isActive() : this.options.queryFn === Fe || !this.isFetched();
	}
	isFetched() {
		return this.state.dataUpdateCount + this.state.errorUpdateCount > 0;
	}
	isStatic() {
		return this.state.data !== void 0 && this.getObserversCount() > 0 && this.observers.some((e) => D(e.options.staleTime, this) === "static");
	}
	isStale() {
		return this.getObserversCount() > 0 ? this.observers.some((e) => e.getCurrentResult().isStale) : this.state.data === void 0 || this.state.isInvalidated;
	}
	isStaleByTime(e = 0) {
		return this.state.data === void 0 ? !0 : e === "static" ? !1 : this.state.isInvalidated ? !0 : !xe(this.state.dataUpdatedAt, e);
	}
	onFocus() {
		this.observers.find((e) => e.shouldFetchOnWindowFocus())?.refetch({ cancelRefetch: !1 }), this.#a?.continue();
	}
	onOnline() {
		this.observers.find((e) => e.shouldFetchOnReconnect())?.refetch({ cancelRefetch: !1 }), this.#a?.continue();
	}
	addObserver(e) {
		this.observers.includes(e) || (this.observers.push(e), this.clearGcTimeout(), this.#r.notify({
			type: "observerAdded",
			query: this,
			observer: e
		}));
	}
	removeObserver(e) {
		let t = this.observers.indexOf(e);
		t !== -1 && (this.observers.splice(t, 1), this.observers.length || (this.#a && (this.#c || this.state.fetchStatus === "paused" && this.state.status === "pending" ? this.#a.cancel({ revert: !0 }) : this.#a.cancelRetry()), this.#l()), this.#r.notify({
			type: "observerRemoved",
			query: this,
			observer: e
		}));
	}
	getObserversCount() {
		return this.observers.length;
	}
	invalidate() {
		this.state.isInvalidated || this.#u({ type: "invalidate" });
	}
	async fetch(e, t) {
		if (this.state.fetchStatus !== "idle" && this.#a?.status() !== "rejected") {
			if (this.state.data !== void 0 && t?.cancelRefetch) this.cancel({ silent: !0 });
			else if (this.#a && this.#o) return this.#a.continueRetry(), this.#o;
		}
		if (e && this.setOptions(e), !this.options.queryFn) {
			let e = this.observers.find((e) => e.options.queryFn);
			e && this.setOptions(e.options);
		}
		let n = new AbortController(), r = (e) => {
			Object.defineProperties(e, {
				[Re]: {
					value: n.signal,
					enumerable: !0
				},
				signal: {
					enumerable: !0,
					get: () => (this.#c = !0, n.signal)
				}
			});
		}, i = () => {
			let e = Ie(this.options, t), n = (() => {
				let e = {
					client: this.#i,
					queryKey: this.queryKey,
					meta: this.meta
				};
				return r(e), e;
			})();
			return this.#c = !1, this.options.persister ? this.options.persister(e, n, this) : e(n);
		}, a = (() => {
			let e = {
				fetchOptions: t,
				options: this.options,
				queryKey: this.queryKey,
				client: this.#i,
				state: this.state,
				fetchFn: i
			};
			return r(e), e;
		})();
		(this.#e === "infinite" ? He(this.options.pages) : this.options.behavior)?.onFetch(a, this), this.#n = this.state, (this.state.fetchStatus === "idle" || this.state.fetchMeta !== a.fetchOptions?.meta) && this.#u({
			type: "fetch",
			meta: a.fetchOptions?.meta
		});
		let o = this.#a = Qe({
			initialPromise: t?.initialPromise,
			fn: a.fetchFn,
			onCancel: (e) => {
				e instanceof Ze && e.revert && this.setState({
					...this.#n,
					fetchStatus: "idle"
				}), n.abort();
			},
			onFail: (e, t) => {
				this.#u({
					type: "failed",
					failureCount: e,
					error: t
				});
			},
			onPause: () => {
				this.#u({ type: "pause" });
			},
			onContinue: () => {
				this.#u({ type: "continue" });
			},
			retry: a.options.retry,
			retryDelay: a.options.retryDelay,
			networkMode: a.options.networkMode,
			canRun: () => !0
		}), s = (async () => {
			try {
				let e = await o.promise;
				if (e === void 0) throw Error(`${this.queryHash} data is undefined`);
				return this.setData(e), this.#r.config.onSuccess?.(e, this), this.#r.config.onSettled?.(e, this.state.error, this), e;
			} catch (e) {
				if (e instanceof Ze) {
					if (e.silent) {
						if (this.#a !== o && this.#o) return this.#o;
						throw e;
					}
					if (e.revert) {
						if (this.state.data === void 0) throw e;
						return this.state.data;
					}
				}
				throw this.#u({
					type: "error",
					error: e
				}), this.#r.config.onError?.(e, this), this.#r.config.onSettled?.(this.state.data, e, this), e;
			} finally {
				this.#a === o && (this.#a = void 0, this.#o = void 0), this.#l();
			}
		})();
		return this.#o = s, o.start(), s;
	}
	#l() {
		this.#r.get(this.queryHash) === this && this.scheduleGc();
	}
	#u(e) {
		let t = (t) => {
			switch (e.type) {
				case "failed": return {
					...t,
					fetchFailureCount: e.failureCount,
					fetchFailureReason: e.error
				};
				case "pause": return {
					...t,
					fetchStatus: "paused"
				};
				case "continue": return {
					...t,
					fetchStatus: "fetching"
				};
				case "fetch": return {
					...t,
					...et(t.data, this.options),
					fetchMeta: e.meta ?? null
				};
				case "success": {
					let n = {
						...t,
						...tt(e.data, e.dataUpdatedAt),
						dataUpdateCount: t.dataUpdateCount + 1,
						...!e.manual && {
							fetchStatus: "idle",
							fetchFailureCount: 0,
							fetchFailureReason: null
						}
					};
					return this.#n = e.manual ? n : void 0, n;
				}
				case "error": {
					let n = e.error;
					return {
						...t,
						error: n,
						errorUpdateCount: t.errorUpdateCount + 1,
						errorUpdatedAt: Date.now(),
						fetchFailureCount: t.fetchFailureCount + 1,
						fetchFailureReason: n,
						fetchStatus: "idle",
						status: "error",
						isInvalidated: !0
					};
				}
				case "invalidate": return {
					...t,
					isInvalidated: !0
				};
				case "setState": return {
					...t,
					...e.state
				};
			}
		};
		this.state = t(this.state), k.batch(() => {
			this.observers.slice().forEach((e) => {
				e.onQueryUpdate();
			}), this.#r.notify({
				query: this,
				type: "updated",
				action: e
			});
		});
	}
};
function et(e, t) {
	return {
		fetchFailureCount: 0,
		fetchFailureReason: null,
		fetchStatus: Xe(t.networkMode) ? "fetching" : "paused",
		...e === void 0 && {
			error: null,
			status: "pending"
		}
	};
}
function tt(e, t) {
	return {
		data: e,
		dataUpdatedAt: t ?? Date.now(),
		error: null,
		isInvalidated: !1,
		status: "success"
	};
}
function nt(e) {
	let t = typeof e.initialData == "function" ? e.initialData() : e.initialData, n = t !== void 0, r = n ? typeof e.initialDataUpdatedAt == "function" ? e.initialDataUpdatedAt() : e.initialDataUpdatedAt : 0;
	return {
		data: t,
		dataUpdateCount: 0,
		dataUpdatedAt: n ? r ?? Date.now() : 0,
		error: null,
		errorUpdateCount: 0,
		errorUpdatedAt: 0,
		fetchFailureCount: 0,
		fetchFailureReason: null,
		fetchMeta: null,
		isInvalidated: !1,
		status: n ? "success" : "pending",
		fetchStatus: "idle"
	};
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/queryObserver.js
var rt = class extends me {
	#e;
	#t = void 0;
	#n = void 0;
	#r = void 0;
	#i;
	#a;
	#o;
	#s;
	#c;
	#l;
	#u;
	#d;
	#f;
	#p = /* @__PURE__ */ new Set();
	constructor(e, t) {
		super(), this.options = t, this.#e = e, this.#a = null, this.bindMethods(), this.setOptions(t);
	}
	bindMethods() {
		this.refetch = this.refetch.bind(this);
	}
	onSubscribe() {
		this.listeners.size === 1 && (this.#t.addObserver(this), at(this.#t, this.options) ? this.#m() : this.updateResult(), this.#y());
	}
	onUnsubscribe() {
		this.hasListeners() || this.destroy();
	}
	shouldFetchOnReconnect() {
		return ot(this.#t, this.options, this.options.refetchOnReconnect);
	}
	shouldFetchOnWindowFocus() {
		return ot(this.#t, this.options, this.options.refetchOnWindowFocus);
	}
	destroy() {
		this.listeners = /* @__PURE__ */ new Set(), this.#b(), this.#x(), this.#t.removeObserver(this);
	}
	setOptions(e) {
		let t = this.options, n = this.#t;
		if (this.options = this.#e.defaultQueryOptions(e), this.options.enabled !== void 0 && typeof this.options.enabled != "boolean" && typeof this.options.enabled != "function" && typeof D(this.options.enabled, this.#t) != "boolean") throw Error("Expected enabled to be a boolean or a callback that returns a boolean");
		this.#S(), this.#t.setOptions(this.options), t._defaulted && !Oe(this.options, t) && this.#e.getQueryCache().notify({
			type: "observerOptionsUpdated",
			query: this.#t,
			observer: this
		});
		let r = this.hasListeners();
		r && st(this.#t, n, this.options, t) && this.#m(), this.updateResult(), r && (this.#t !== n || D(this.options.enabled, this.#t) !== D(t.enabled, this.#t) || D(this.options.staleTime, this.#t) !== D(t.staleTime, this.#t)) && this.#g();
		let i = this.#_();
		r && (this.#t !== n || D(this.options.enabled, this.#t) !== D(t.enabled, this.#t) || i !== this.#f) && this.#v(i);
	}
	getOptimisticResult(e) {
		let t = this.#e.getQueryCache().build(this.#e, e), n = this.createResult(t, e);
		return Oe(this.getCurrentResult(), n) || (this.#r = n, this.#i = e), n;
	}
	getCurrentResult() {
		return this.#r;
	}
	trackResult(e, t) {
		return new Proxy(e, { get: (e, n) => (this.trackProp(n), t?.(n), Reflect.get(e, n)) });
	}
	trackProp(e) {
		this.#p.add(e);
	}
	getCurrentQuery() {
		return this.#t;
	}
	refetch({ ...e } = {}) {
		return this.fetch({ ...e });
	}
	fetchOptimistic(e) {
		let t = this.#e.defaultQueryOptions(e), n = this.#e.getQueryCache().build(this.#e, t), r = () => {}, i, a = new Promise((e) => {
			i = e, r = this.#e.getQueryCache().subscribe((i) => {
				i.type === "updated" && i.query.queryHash === n.queryHash && n.state.data !== void 0 && (r(), e(this.createResult(n, t)));
			});
		});
		return Promise.race([n.fetch(t).then(() => {
			let e = this.createResult(n, t);
			return i?.(e), e;
		}).finally(() => {
			r();
		}), a]);
	}
	fetch(e) {
		return this.#m({
			...e,
			cancelRefetch: e.cancelRefetch ?? !0
		}).then(() => (this.updateResult(), this.#r));
	}
	#m(e) {
		this.#S();
		let t = this.#t.fetch(this.options, e);
		return e?.throwOnError || (t = t.catch(E)), t;
	}
	#h(e) {
		return !Ve() && D(this.options.enabled, this.#t) !== !1 && be(e);
	}
	#g() {
		this.#b();
		let e = D(this.options.staleTime, this.#t);
		if (this.#r.isStale || !this.#h(e)) return;
		let t = xe(this.#r.dataUpdatedAt, e) + 1;
		this.#u = T.setTimeout(() => {
			this.#r.isStale || this.updateResult();
		}, t);
	}
	#_() {
		return D(this.options.refetchInterval, this.#t) ?? !1;
	}
	#v(e) {
		this.#x(), this.#f = e, this.#f !== 0 && this.#h(this.#f) && (this.#d = T.setInterval(() => {
			(this.options.refetchIntervalInBackground || he.isFocused()) && this.#m();
		}, this.#f));
	}
	#y() {
		this.#g(), this.#v(this.#_());
	}
	#b() {
		this.#u !== void 0 && (T.clearTimeout(this.#u), this.#u = void 0);
	}
	#x() {
		this.#d !== void 0 && (T.clearInterval(this.#d), this.#d = void 0);
	}
	createResult(e, t) {
		let n = this.#t, r = this.options, i = this.#r, a = this.#i, o = e === n ? this.#n : e.state, { state: s } = e, c = { ...s }, l = !1, u;
		if (t._optimisticResults) {
			let i = this.hasListeners(), a = !i && at(e, t), o = i && st(e, n, t, r);
			(a || o) && (c = {
				...c,
				...et(s.data, e.options)
			}), t._optimisticResults === "isRestoring" && (c.fetchStatus = "idle");
		}
		let { error: d, errorUpdatedAt: f, status: p } = c;
		u = c.data;
		let m = !1;
		if (t.placeholderData !== void 0 && u === void 0 && p === "pending") {
			let e, n = i?.isPlaceholderData && t.placeholderData === a?.placeholderData;
			n ? (e = i.data, m = !0) : e = typeof t.placeholderData == "function" ? t.placeholderData(this.#l?.state.data, this.#l) : t.placeholderData, (n || e !== void 0) && (p = "success", u = Ne(t.select && !m ? this.#s : i?.data, e, t), l = !0);
		}
		if (t.select && u !== void 0 && !m) {
			if (u === this.#s && t.select === this.#o) u = this.#c;
			else try {
				this.#o = t.select, this.#s = u, u = t.select(u), u = Ne(i?.data, u, t), this.#c = u, this.#a = null;
			} catch (e) {
				this.#a = e;
			}
		} else u === void 0 && (this.#s = void 0, this.#a = null);
		this.#a && (d = this.#a, u = this.#c, f = i?.error === d ? i.errorUpdatedAt : Date.now(), p = "error", l = !1);
		let h = c.fetchStatus === "fetching", g = p === "pending", _ = p === "error", ee = g && h, v = u !== void 0;
		return {
			status: p,
			fetchStatus: c.fetchStatus,
			isPending: g,
			isSuccess: p === "success",
			isError: _,
			isInitialLoading: ee,
			isLoading: ee,
			data: u,
			dataUpdatedAt: c.dataUpdatedAt,
			error: d,
			errorUpdatedAt: f,
			failureCount: c.fetchFailureCount,
			failureReason: c.fetchFailureReason,
			errorUpdateCount: c.errorUpdateCount,
			isFetched: e.isFetched(),
			isFetchedAfterMount: c.dataUpdateCount > o.dataUpdateCount || c.errorUpdateCount > o.errorUpdateCount,
			isFetching: h,
			isRefetching: h && !g,
			isLoadingError: _ && !v,
			isPaused: c.fetchStatus === "paused",
			isPlaceholderData: l,
			isRefetchError: _ && v,
			isStale: ct(e, t),
			refetch: this.refetch,
			isEnabled: D(t.enabled, e) !== !1
		};
	}
	updateResult() {
		let e = this.#r, t = this.createResult(this.#t, this.options);
		if (this.#i = this.options, this.#t.state.data !== void 0 && (this.#l = this.#t), Oe(t, e)) return;
		this.#r = t;
		let n = (() => {
			if (!e) return !0;
			let { notifyOnChangeProps: t } = this.options, n = typeof t == "function" ? t() : t;
			if (n === "all" || !n && !this.#p.size || this.options.throwOnError && this.#r.error !== e.error) return !0;
			for (let t of n ?? this.#p) if (this.#r[t] !== e[t]) return !0;
			return !1;
		})();
		k.batch(() => {
			n && this.listeners.forEach((e) => {
				e(this.#r);
			}), this.#e.getQueryCache().notify({
				query: this.#t,
				type: "observerResultsUpdated"
			});
		});
	}
	#S() {
		let e = this.#e.getQueryCache().build(this.#e, this.options);
		if (e === this.#t) return;
		let t = this.#t;
		this.#t = e, this.#n = e.state, this.hasListeners() && (t?.removeObserver(this), e.addObserver(this));
	}
	onQueryUpdate() {
		this.updateResult(), this.hasListeners() && this.#y();
	}
};
function it(e, t) {
	return D(t.enabled, e) !== !1 && e.state.data === void 0 && (e.state.status !== "error" || D(t.retryOnMount, e) !== !1);
}
function at(e, t) {
	return it(e, t) || e.state.data !== void 0 && ot(e, t, t.refetchOnMount);
}
function ot(e, t, n) {
	if (D(t.enabled, e) !== !1 && D(t.staleTime, e) !== "static") {
		let r = D(n, e);
		return r === "always" || r !== !1 && ct(e, t);
	}
	return !1;
}
function st(e, t, n, r) {
	return (e !== t || D(r.enabled, e) === !1) && (!n.suspense || e.state.status !== "error") && ct(e, n);
}
function ct(e, t) {
	return D(t.enabled, e) !== !1 && e.isStaleByTime(D(t.staleTime, e));
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/mutation.js
var lt = class extends qe {
	#e;
	#t;
	#n;
	#r;
	constructor(e) {
		super(), this.#e = e.client, this.mutationId = e.mutationId, this.#n = e.mutationCache, this.#t = [], this.state = e.state || ut(), this.setOptions(e.options), this.scheduleGc();
	}
	setOptions(e) {
		this.options = e, this.updateGcTime(this.options.gcTime);
	}
	get meta() {
		return this.options.meta;
	}
	addObserver(e) {
		this.#t.includes(e) || (this.#t.push(e), this.clearGcTimeout(), this.#n.notify({
			type: "observerAdded",
			mutation: this,
			observer: e
		}));
	}
	removeObserver(e) {
		this.#t = this.#t.filter((t) => t !== e), this.#n.has(this) && this.scheduleGc(), this.#n.notify({
			type: "observerRemoved",
			mutation: this,
			observer: e
		});
	}
	optionalRemove() {
		this.#t.length || (this.state.status === "pending" ? this.scheduleGc() : this.#n.remove(this));
	}
	continue() {
		return this.#r?.continue() ?? (this.state.status === "pending" ? this.execute(this.state.variables) : Promise.resolve());
	}
	async execute(e) {
		let t = () => {
			this.#i({ type: "continue" });
		}, n = {
			client: this.#e,
			meta: this.options.meta,
			mutationKey: this.options.mutationKey
		}, r = this.#r = Qe({
			fn: () => this.options.mutationFn ? this.options.mutationFn(e, n) : Promise.reject(/* @__PURE__ */ Error("No mutationFn found")),
			onFail: (e, t) => {
				this.#i({
					type: "failed",
					failureCount: e,
					error: t
				});
			},
			onPause: () => {
				this.#i({ type: "pause" });
			},
			onContinue: t,
			retry: this.options.retry ?? 0,
			retryDelay: this.options.retryDelay,
			networkMode: this.options.networkMode,
			canRun: () => this.#n.canRun(this)
		}), i = this.state.status === "pending", a = !r.canStart();
		try {
			if (i) t();
			else {
				this.#i({
					type: "pending",
					variables: e,
					isPaused: a
				}), this.#n.config.onMutate && await this.#n.config.onMutate(e, this, n);
				let t = await this.options.onMutate?.(e, n);
				t !== this.state.context && this.#i({
					type: "pending",
					context: t,
					variables: e,
					isPaused: a
				});
			}
			this.state.isPaused && r.canStart() && t();
			let o = await r.start();
			return await this.#n.config.onSuccess?.(o, e, this.state.context, this, n), await this.options.onSuccess?.(o, e, this.state.context, n), await this.#n.config.onSettled?.(o, null, this.state.variables, this.state.context, this, n), await this.options.onSettled?.(o, null, e, this.state.context, n), this.#i({
				type: "success",
				data: o
			}), o;
		} catch (t) {
			try {
				await this.#n.config.onError?.(t, e, this.state.context, this, n);
			} catch (e) {
				Promise.reject(e);
			}
			try {
				await this.options.onError?.(t, e, this.state.context, n);
			} catch (e) {
				Promise.reject(e);
			}
			try {
				await this.#n.config.onSettled?.(void 0, t, this.state.variables, this.state.context, this, n);
			} catch (e) {
				Promise.reject(e);
			}
			try {
				await this.options.onSettled?.(void 0, t, e, this.state.context, n);
			} catch (e) {
				Promise.reject(e);
			}
			throw this.#i({
				type: "error",
				error: t
			}), t;
		} finally {
			this.#r === r && (this.#r = void 0), this.#n.runNext(this);
		}
	}
	#i(e) {
		let t = (t) => {
			switch (e.type) {
				case "failed": return {
					...t,
					failureCount: e.failureCount,
					failureReason: e.error
				};
				case "pause": return {
					...t,
					isPaused: !0
				};
				case "continue": return {
					...t,
					isPaused: !1
				};
				case "pending": return {
					...t,
					context: e.context,
					data: void 0,
					failureCount: 0,
					failureReason: null,
					error: null,
					isPaused: e.isPaused,
					status: "pending",
					variables: e.variables,
					submittedAt: Date.now()
				};
				case "success": return {
					...t,
					data: e.data,
					failureCount: 0,
					failureReason: null,
					error: null,
					status: "success",
					isPaused: !1
				};
				case "error": return {
					...t,
					data: void 0,
					error: e.error,
					failureCount: t.failureCount + 1,
					failureReason: e.error,
					isPaused: !1,
					status: "error"
				};
			}
		};
		this.state = t(this.state), k.batch(() => {
			this.#t.forEach((t) => {
				t.onMutationUpdate(e);
			}), this.#n.notify({
				mutation: this,
				type: "updated",
				action: e
			});
		});
	}
};
function ut() {
	return {
		context: void 0,
		data: void 0,
		error: null,
		failureCount: 0,
		failureReason: null,
		isPaused: !1,
		status: "idle",
		variables: void 0,
		submittedAt: 0
	};
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/mutationCache.js
var dt = class extends me {
	#e;
	#t;
	#n;
	constructor(e = {}) {
		super(), this.config = e, this.#e = /* @__PURE__ */ new Set(), this.#t = /* @__PURE__ */ new Map(), this.#n = 0;
	}
	build(e, t, n) {
		let r = new lt({
			client: e,
			mutationCache: this,
			mutationId: ++this.#n,
			options: e.defaultMutationOptions(t),
			state: n
		});
		return this.add(r), r;
	}
	add(e) {
		this.#e.add(e);
		let t = ft(e);
		if (typeof t == "string") {
			let n = this.#t.get(t);
			n ? n.push(e) : this.#t.set(t, [e]);
		}
		this.notify({
			type: "added",
			mutation: e
		});
	}
	remove(e) {
		if (this.#e.delete(e)) {
			e.destroy();
			let t = ft(e);
			if (typeof t == "string") {
				let n = this.#t.get(t);
				if (n) {
					if (n.length > 1) {
						let t = n.indexOf(e);
						t !== -1 && n.splice(t, 1);
					} else n[0] === e && this.#t.delete(t);
				}
			}
		}
		this.notify({
			type: "removed",
			mutation: e
		});
	}
	has(e) {
		return this.#e.has(e);
	}
	canRun(e) {
		let t = ft(e);
		if (typeof t == "string") {
			let n = this.#t.get(t)?.find((e) => e.state.status === "pending");
			return !n || n === e;
		}
		return !0;
	}
	runNext(e) {
		let t = ft(e);
		return typeof t == "string" ? (this.#t.get(t)?.find((t) => t !== e && t.state.isPaused))?.continue() ?? Promise.resolve() : Promise.resolve();
	}
	clear() {
		k.batch(() => {
			let e = this.getAll();
			this.#e.clear(), this.#t.clear(), e.forEach((e) => e.destroy()), e.forEach((e) => {
				this.notify({
					type: "removed",
					mutation: e
				});
			});
		});
	}
	getAll() {
		return Array.from(this.#e);
	}
	find(e) {
		let t = {
			exact: !0,
			...e
		};
		return this.getAll().find((e) => Ce(t, e));
	}
	findAll(e = {}) {
		return this.getAll().filter((t) => Ce(e, t));
	}
	notify(e) {
		k.batch(() => {
			this.listeners.forEach((t) => {
				t(e);
			});
		});
	}
	resumePausedMutations() {
		let e = this.getAll().filter((e) => e.state.isPaused);
		return k.batch(() => Promise.all(e.map((e) => e.continue().catch(E))));
	}
};
function ft(e) {
	return e.options.scope?.id;
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/mutationObserver.js
var pt = class extends me {
	#e;
	#t = void 0;
	#n;
	#r;
	constructor(e, t) {
		super(), this.#e = e, this.setOptions(t), this.bindMethods(), this.#i();
	}
	bindMethods() {
		this.mutate = this.mutate.bind(this), this.reset = this.reset.bind(this);
	}
	setOptions(e) {
		let t = this.options;
		this.options = this.#e.defaultMutationOptions(e), t && !Oe(this.options, t) && this.#e.getMutationCache().notify({
			type: "observerOptionsUpdated",
			mutation: this.#n,
			observer: this
		}), t?.mutationKey && this.options.mutationKey && O(t.mutationKey) !== O(this.options.mutationKey) ? this.reset() : this.#n?.state.status === "pending" && this.#n.setOptions(this.options);
	}
	onSubscribe() {
		this.listeners.size === 1 && this.#n && (this.#n.addObserver(this), this.#i());
	}
	onUnsubscribe() {
		this.hasListeners() || this.#n?.removeObserver(this);
	}
	onMutationUpdate(e) {
		this.#i(), this.#a(e);
	}
	getCurrentResult() {
		return this.#t;
	}
	reset() {
		this.#n?.removeObserver(this), this.#n = void 0, this.#i(), this.#a();
	}
	mutate(e, t) {
		return this.#r = t, this.#n?.removeObserver(this), this.#n = this.#e.getMutationCache().build(this.#e, this.options), this.#n.addObserver(this), this.#n.execute(e);
	}
	#i() {
		let e = this.#n?.state ?? ut();
		this.#t = {
			...e,
			isPending: e.status === "pending",
			isSuccess: e.status === "success",
			isError: e.status === "error",
			isIdle: e.status === "idle",
			mutate: this.mutate,
			reset: this.reset
		};
	}
	#a(e) {
		k.batch(() => {
			let t = this.#r;
			if (t && this.hasListeners()) {
				let n = this.#t.variables, r = this.#t.context, i = {
					client: this.#e,
					meta: this.options.meta,
					mutationKey: this.options.mutationKey
				};
				if (e?.type === "success") {
					try {
						t.onSuccess?.(e.data, n, r, i);
					} catch (e) {
						Promise.reject(e);
					}
					try {
						t.onSettled?.(e.data, null, n, r, i);
					} catch (e) {
						Promise.reject(e);
					}
				} else if (e?.type === "error") {
					try {
						t.onError?.(e.error, n, r, i);
					} catch (e) {
						Promise.reject(e);
					}
					try {
						t.onSettled?.(void 0, e.error, n, r, i);
					} catch (e) {
						Promise.reject(e);
					}
				}
			}
			this.listeners.forEach((e) => {
				e(this.#t);
			});
		});
	}
}, mt = class extends me {
	#e;
	constructor(e = {}) {
		super(), this.config = e, this.#e = /* @__PURE__ */ new Map();
	}
	build(e, t, n) {
		let r = t.queryKey, i = t.queryHash ?? we(r, t), a = this.get(i);
		return a || (a = new $e({
			client: e,
			queryKey: r,
			queryHash: i,
			options: e.defaultQueryOptions(t),
			state: n,
			defaultOptions: e.getQueryDefaults(r)
		}), this.add(a)), a;
	}
	add(e) {
		this.#e.has(e.queryHash) || (this.#e.set(e.queryHash, e), this.notify({
			type: "added",
			query: e
		}));
	}
	remove(e) {
		this.#e.get(e.queryHash) === e && (e.destroy(), this.#e.delete(e.queryHash), this.notify({
			type: "removed",
			query: e
		}));
	}
	clear() {
		k.batch(() => {
			this.getAll().forEach((e) => {
				this.remove(e);
			});
		});
	}
	get(e) {
		return this.#e.get(e);
	}
	getAll() {
		return [...this.#e.values()];
	}
	find(e) {
		let t = {
			exact: !0,
			...e
		};
		return this.getAll().find((e) => Se(t, e));
	}
	findAll(e = {}) {
		let t = this.getAll();
		return Object.keys(e).length > 0 ? t.filter((t) => Se(e, t)) : t;
	}
	notify(e) {
		k.batch(() => {
			this.listeners.forEach((t) => {
				t(e);
			});
		});
	}
	onFocus() {
		k.batch(() => {
			this.getAll().forEach((e) => {
				e.onFocus();
			});
		});
	}
	onOnline() {
		k.batch(() => {
			this.getAll().forEach((e) => {
				e.onOnline();
			});
		});
	}
}, ht = class {
	#e;
	#t;
	#n;
	#r;
	#i;
	#a;
	#o;
	#s;
	constructor(e = {}) {
		this.#e = e.queryCache || new mt(), this.#t = e.mutationCache || new dt(), this.#n = e.defaultOptions || {}, this.#r = /* @__PURE__ */ new Map(), this.#i = /* @__PURE__ */ new Map(), this.#a = 0;
	}
	mount() {
		this.#a++, this.#a === 1 && (this.#o = he.subscribe(async (e) => {
			e && (await this.resumePausedMutations(), this.#e.onFocus());
		}), this.#s = Je.subscribe(async (e) => {
			e && (await this.resumePausedMutations(), this.#e.onOnline());
		}));
	}
	unmount() {
		this.#a--, this.#a === 0 && (this.#o?.(), this.#o = void 0, this.#s?.(), this.#s = void 0);
	}
	isFetching(e) {
		return this.#e.findAll({
			...e,
			fetchStatus: "fetching"
		}).length;
	}
	isMutating(e) {
		return this.#t.findAll({
			...e,
			status: "pending"
		}).length;
	}
	getQueryData(e) {
		let t = this.defaultQueryOptions({ queryKey: e });
		return this.#e.get(t.queryHash)?.state.data;
	}
	ensureQueryData(e) {
		let t = this.defaultQueryOptions(e), n = this.#e.build(this, t), r = n.state.data;
		return r === void 0 ? this.fetchQuery(e) : (e.revalidateIfStale && n.isStaleByTime(D(t.staleTime, n)) && this.prefetchQuery(t), Promise.resolve(r));
	}
	getQueriesData(e) {
		return this.#e.findAll(e).map(({ queryKey: e, state: t }) => [e, t.data]);
	}
	setQueryData(e, t, n) {
		let r = this.defaultQueryOptions({ queryKey: e }), i = ye(t, this.#e.get(r.queryHash)?.state.data);
		if (i !== void 0) return this.#e.build(this, r).setData(i, {
			...n,
			manual: !0
		});
	}
	setQueriesData(e, t, n) {
		return k.batch(() => this.#e.findAll(e).map(({ queryKey: e }) => [e, this.setQueryData(e, t, n)]));
	}
	getQueryState(e) {
		let t = this.defaultQueryOptions({ queryKey: e });
		return this.#e.get(t.queryHash)?.state;
	}
	removeQueries(e) {
		let t = this.#e;
		k.batch(() => {
			t.findAll(e).forEach((e) => {
				t.remove(e);
			});
		});
	}
	resetQueries(e, t) {
		let n = this.#e;
		return k.batch(() => {
			let r = n.findAll(e), i = new Set(r);
			return r.forEach((e) => {
				e.reset();
			}), this.refetchQueries({
				type: "active",
				predicate: (e) => i.has(e)
			}, t);
		});
	}
	cancelQueries(e, t = {}) {
		let n = {
			revert: !0,
			...t
		}, r = k.batch(() => this.#e.findAll(e).map((e) => e.cancel(n)));
		return Promise.all(r).then(E).catch(E);
	}
	invalidateQueries(e, t = {}) {
		return k.batch(() => (this.#e.findAll(e).forEach((e) => {
			e.invalidate();
		}), e?.refetchType === "none" ? Promise.resolve() : this.refetchQueries({
			...e,
			type: e?.refetchType ?? e?.type ?? "active"
		}, t)));
	}
	refetchQueries(e, t = {}) {
		let n = {
			...t,
			cancelRefetch: t.cancelRefetch ?? !0
		}, r = k.batch(() => this.#e.findAll(e).filter((e) => !e.isDisabled() && !e.isStatic()).map((e) => {
			let t = e.fetch(void 0, n), r = e.state.fetchStatus === "paused";
			return (!n.throwOnError || r) && (t = t.catch(E)), r ? Promise.resolve() : t;
		}));
		return Promise.all(r).then(E);
	}
	async query(e) {
		let t = this.defaultQueryOptions(e);
		t.retry === void 0 && (t.retry = !1);
		let n = this.#e.build(this, t), r = n.isStaleByTime(D(t.staleTime, n)) ? await n.fetch(t) : n.state.data, i = t.select;
		return i ? i(r) : r;
	}
	fetchQuery(e) {
		let t = this.defaultQueryOptions(e);
		t.retry === void 0 && (t.retry = !1);
		let n = this.#e.build(this, t);
		return n.isStaleByTime(D(t.staleTime, n)) ? n.fetch(t) : Promise.resolve(n.state.data);
	}
	prefetchQuery(e) {
		return this.fetchQuery(e).then(E).catch(E);
	}
	infiniteQuery(e) {
		return e._type = "infinite", this.query(e);
	}
	fetchInfiniteQuery(e) {
		return e._type = "infinite", this.fetchQuery(e);
	}
	prefetchInfiniteQuery(e) {
		return this.fetchInfiniteQuery(e).then(E).catch(E);
	}
	ensureInfiniteQueryData(e) {
		return e._type = "infinite", this.ensureQueryData(e);
	}
	resumePausedMutations() {
		return Je.isOnline() ? this.#t.resumePausedMutations() : Promise.resolve();
	}
	getQueryCache() {
		return this.#e;
	}
	getMutationCache() {
		return this.#t;
	}
	getDefaultOptions() {
		return this.#n;
	}
	setDefaultOptions(e) {
		this.#n = e;
	}
	setQueryDefaults(e, t) {
		this.#r.set(O(e), {
			queryKey: e,
			defaultOptions: t
		});
	}
	getQueryDefaults(e) {
		let t = [...this.#r.values()], n = {};
		return t.forEach((t) => {
			Te(e, t.queryKey) && Object.assign(n, t.defaultOptions);
		}), n;
	}
	setMutationDefaults(e, t) {
		this.#i.set(O(e), {
			mutationKey: e,
			defaultOptions: t
		});
	}
	getMutationDefaults(e) {
		let t = [...this.#i.values()], n = {};
		return t.forEach((t) => {
			Te(e, t.mutationKey) && Object.assign(n, t.defaultOptions);
		}), n;
	}
	defaultQueryOptions(e) {
		if (e._defaulted) return e;
		let t = {
			...this.#n.queries,
			...this.getQueryDefaults(e.queryKey),
			...e,
			_defaulted: !0
		};
		return t.queryHash ||= we(t.queryKey, t), t.refetchOnReconnect === void 0 && (t.refetchOnReconnect = t.networkMode !== "always"), t.throwOnError === void 0 && (t.throwOnError = !!t.suspense), !t.networkMode && t.persister && (t.networkMode = "offlineFirst"), t.queryFn === Fe && (t.enabled = !1), t;
	}
	defaultMutationOptions(e) {
		return e?._defaulted ? e : {
			...this.#n.mutations,
			...e?.mutationKey && this.getMutationDefaults(e.mutationKey),
			...e,
			_defaulted: !0
		};
	}
	clear() {
		this.#e.clear(), this.#t.clear();
	}
}, gt = (e, t, n) => {
	let r = n?.state.status === "error" && typeof e.throwOnError == "function" ? Le(e.throwOnError, [n.state.error, n]) : e.throwOnError;
	(e.suspense || r) && (t.isReset() || (e.retryOnMount = !1));
}, _t = (e) => {
	x.useEffect(() => {
		e.clearReset();
	}, [e]);
}, vt = ({ result: e, errorResetBoundary: t, throwOnError: n, query: r, suspense: i }) => e.isError && !t.isReset() && !e.isFetching && r && (i && e.data === void 0 || Le(n, [e.error, r])), yt = (e) => {
	if (e.suspense) {
		let t = 1e3, n = (e) => e === "static" ? e : Math.max(e ?? t, t), r = e.staleTime;
		e.staleTime = typeof r == "function" ? (...e) => n(r(...e)) : n(r), typeof e.gcTime == "number" && (e.gcTime = Math.max(e.gcTime, t));
	}
}, bt = (e, t) => e?.suspense && t.isPending, xt = (e, t, n) => t.fetchOptimistic(e).catch(() => {
	n.clearReset();
});
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/useBaseQuery.js
function St(e, t, n) {
	let r = se(), i = pe(), a = le(n), o = a.defaultQueryOptions(e), s = a.getQueryCache().get(o.queryHash), c = e.subscribed !== !1;
	o._optimisticResults = r ? "isRestoring" : c ? "optimistic" : void 0, yt(o), gt(o, i, s), _t(i);
	let [l] = x.useState(() => new t(a, o)), u = l.getOptimisticResult(o);
	x.useEffect(() => {
		l.setOptions(o);
	}, [o, l]);
	let d = !r && c;
	if (x.useSyncExternalStore(x.useCallback((e) => {
		let t = d ? l.subscribe(k.batchCalls(e)) : E;
		return l.updateResult(), t;
	}, [l, d]), () => l.getCurrentResult(), () => l.getCurrentResult()), bt(o, u)) throw xt(o, l, i);
	if (vt({
		result: u,
		errorResetBoundary: i,
		throwOnError: o.throwOnError,
		query: s,
		suspense: o.suspense
	})) throw u.error;
	return o.notifyOnChangeProps ? u : l.trackResult(u);
}
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/useQuery.js
function Ct(e, t) {
	return St(e, rt, t);
}
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/useMutation.js
function wt(e, t) {
	let n = le(t), [r] = x.useState(() => new pt(n, e));
	x.useEffect(() => {
		r.setOptions(e);
	}, [r, e]);
	let i = x.useSyncExternalStore(x.useCallback((e) => r.subscribe(k.batchCalls(e)), [r]), () => r.getCurrentResult(), () => r.getCurrentResult()), a = x.useCallback((...e) => {
		r.mutate(e[0], e[1]).catch(E);
	}, [r]);
	if (i.error && Le(r.options.throwOnError, [i.error])) throw i.error;
	return {
		...i,
		mutate: a,
		mutateAsync: i.mutate
	};
}
// studio-src/format.ts
function Tt(e) {
	let t = new Date(e);
	return Number.isNaN(t.getTime()) ? e : t.toLocaleString();
}
// studio-src/EntryCodesTable.tsx
function Et(e) {
	return e === null ? "Never" : Tt(e);
}
function Dt({ codes: t, onRevoke: n }) {
	return t.length === 0 ? /* @__PURE__ */ C(o, {
		title: "No entry codes",
		description: "Mint a code to hand out — anyone who opens its chat link enters the gated route."
	}) : /* @__PURE__ */ C(l, {
		label: "Entry codes",
		children: /* @__PURE__ */ w(g, { children: [/* @__PURE__ */ C(m, { children: /* @__PURE__ */ w(h, { children: [
			/* @__PURE__ */ C(p, { children: "Label" }),
			/* @__PURE__ */ C(p, { children: "Created" }),
			/* @__PURE__ */ C(p, { children: "Expires" }),
			n === null ? null : /* @__PURE__ */ C(p, { "aria-label": "Actions" })
		] }) }), /* @__PURE__ */ C(d, { children: t.map((t) => /* @__PURE__ */ w(h, { children: [
			/* @__PURE__ */ C(f, { children: t.label ?? "—" }),
			/* @__PURE__ */ C(f, { children: Tt(t.created_at) }),
			/* @__PURE__ */ C(f, { children: Et(t.expires_at) }),
			n === null ? null : /* @__PURE__ */ C(f, {
				style: { textAlign: "right" },
				children: /* @__PURE__ */ C(e, {
					variant: "ghost",
					"aria-label": `Revoke entry code ${t.label ?? t.code_id}`,
					onClick: () => {
						n(t.code_id);
					},
					children: "Revoke"
				})
			})
		] }, t.code_id)) })] })
	});
}
// studio-src/compose-chat-url.ts
function Ot(e, t, n, r) {
	return `${(e === "" ? window.location.origin : e).replace(/\/+$/, "")}${t}/chat/${encodeURIComponent(n)}?tai_entry=${encodeURIComponent(r)}`;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/util.js
function kt(e) {
	let t = Object.values(e).filter((e) => typeof e == "number");
	return Object.entries(e).filter(([e, n]) => t.indexOf(+e) === -1).map(([e, t]) => t);
}
function At(e, t = "|") {
	return e.map((e) => Xt(e)).join(t);
}
function jt(e, t) {
	return typeof t == "bigint" ? t.toString() : t;
}
var Mt = class {
	constructor(e) {
		this._getter = e, this._value = void 0;
	}
	get value() {
		let e = this._getter;
		return e !== void 0 && (this._value = e(), this._getter = void 0), this._value;
	}
};
function Nt(e) {
	return new Mt(e);
}
function Pt(e) {
	return e == null;
}
function Ft(e) {
	let t = +!!e.startsWith("^"), n = e.endsWith("$") ? e.length - 1 : e.length;
	return e.slice(t, n);
}
function A(e, t, n) {
	Object.defineProperty(e, t, {
		value: n,
		writable: !0,
		enumerable: !0,
		configurable: !0
	});
}
function It(e) {
	let t = Object.getOwnPropertyDescriptor(e, "shape");
	return t?.get ? t.get.raw : t?.value;
}
function j(e) {
	return It(e._zod.def) ?? e._zod.def.shape;
}
function Lt(e, t, n) {
	Object.defineProperty(e, t, {
		get() {
			let e = n();
			return A(this, t, e), e;
		},
		enumerable: !0,
		configurable: !0
	});
}
function Rt(e, t, n) {
	t in e ? A(e, t, n) : e[t] = n;
}
function zt(e, t, n, r) {
	let i = j(t);
	for (let a of n) {
		let n = Object.getOwnPropertyDescriptor(i, a);
		n.enumerable && (n.get ? Lt(e, a, () => {
			let e = t._zod.def.shape[a];
			return r ? r(e, a) : e;
		}) : Rt(e, a, r ? r(n.value, a) : n.value));
	}
}
function Bt(e, t) {
	for (let n of Reflect.ownKeys(t)) {
		let r = Object.getOwnPropertyDescriptor(t, n);
		r.enumerable && (r.get ? Lt(e, n, () => t[n]) : Rt(e, n, r.value));
	}
}
function M(...e) {
	let t = {};
	for (let n of e) {
		let e = Object.getOwnPropertyDescriptors(n);
		Object.assign(t, e);
	}
	return Object.defineProperties({}, t);
}
function Vt(e) {
	return JSON.stringify(e);
}
function Ht(e) {
	return e.toLowerCase().trim().replace(/[^\w\s-]/g, "").replace(/[\s_-]+/g, "-").replace(/^-+|-+$/g, "");
}
var Ut = "captureStackTrace" in Error ? Error.captureStackTrace : (...e) => {};
function Wt(e) {
	return typeof e == "object" && !!e && !Array.isArray(e);
}
var Gt = /* @__PURE__*/ Nt(() => {
	if (V.jitless || typeof navigator < "u" && navigator?.userAgent?.includes("Cloudflare")) return !1;
	try {
		return Function(""), !0;
	} catch {
		return !1;
	}
});
function Kt(e) {
	if (Wt(e) === !1) return !1;
	let t = e.constructor;
	if (t === void 0 || typeof t != "function") return !0;
	let n = t.prototype;
	return Wt(n) !== !1 && Object.prototype.hasOwnProperty.call(n, "isPrototypeOf") !== !1;
}
function qt(e) {
	return Kt(e) ? { ...e } : Array.isArray(e) ? [...e] : e instanceof Map ? new Map(e) : e instanceof Set ? new Set(e) : e;
}
var Jt = /* @__PURE__*/ new Set([
	"string",
	"number",
	"symbol"
]);
function Yt(e) {
	return e.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
function N(e, t, n) {
	let r = new e._zod.constr(t ?? e._zod.def);
	return (!t || n?.parent) && (r._zod.parent = e), r;
}
function P(e) {
	let t = e;
	if (!t) return {};
	if (typeof t == "string") return { error: () => t };
	if (t?.message !== void 0) {
		if (t?.error !== void 0) throw Error("Cannot specify both `message` and `error` params");
		t.error = t.message;
	}
	return delete t.message, typeof t.error == "string" ? {
		...t,
		error: () => t.error
	} : t;
}
function Xt(e) {
	return typeof e == "bigint" ? e.toString() + "n" : typeof e == "string" ? `"${e}"` : `${e}`;
}
function Zt(e) {
	return Object.keys(e).filter((t) => e[t]._zod.optin !== void 0 && e[t]._zod.optout === "optional");
}
var Qt = {
	safeint: [-(2 ** 53 - 1), 2 ** 53 - 1],
	int32: [-0x80000000, 0x7fffffff],
	uint32: [0, 0xffffffff],
	float32: [-34028234663852886e22, 34028234663852886e22],
	float64: [-Number.MAX_VALUE, Number.MAX_VALUE]
}, $t = {
	int64: [/* @__PURE__*/ BigInt("-9223372036854775808"), /* @__PURE__*/ BigInt("9223372036854775807")],
	uint64: [/* @__PURE__*/ BigInt(0), /* @__PURE__*/ BigInt("18446744073709551615")]
};
function en(e, t) {
	let n = e._zod.def, r = n.checks;
	if (r && r.length > 0) throw Error(".pick() cannot be used on object schemas containing refinements");
	let i = {};
	return zt(i, e, tn(e, t)), N(e, M(n, {
		shape: i,
		checks: []
	}));
}
function tn(e, t) {
	let n = j(e), r = [];
	for (let e of Reflect.ownKeys(t)) {
		if (!Object.getOwnPropertyDescriptor(n, e)?.enumerable) throw Error(`Unrecognized key: "${String(e)}"`);
		t[e] && r.push(e);
	}
	return r;
}
function nn(e, t) {
	let n = e._zod.def, r = n.checks;
	if (r && r.length > 0) throw Error(".omit() cannot be used on object schemas containing refinements");
	let i = new Set(tn(e, t)), a = {};
	return zt(a, e, Reflect.ownKeys(j(e)).filter((e) => !i.has(e))), N(e, M(n, {
		shape: a,
		checks: []
	}));
}
function rn(e, t) {
	if (!Kt(t)) throw Error("Invalid input to extend: expected a plain object");
	let n = e._zod.def.checks;
	if (n && n.length > 0) {
		let n = j(e);
		for (let e of Reflect.ownKeys(t)) if (Object.getOwnPropertyDescriptor(n, e) !== void 0) throw Error("Cannot overwrite keys on object schemas containing refinements. Use `.safeExtend()` instead.");
	}
	return N(e, M(e._zod.def, { shape: an(e, t) }));
}
function an(e, t) {
	let n = {};
	return zt(n, e, Reflect.ownKeys(j(e))), Bt(n, t), n;
}
function on(e, t) {
	if (!Kt(t)) throw Error("Invalid input to safeExtend: expected a plain object");
	return N(e, M(e._zod.def, { shape: an(e, t) }));
}
function sn(e, t) {
	if (!t?._zod?.def) throw Error("Invalid input to merge: expected an object schema. To merge a plain shape, use `.extend()`.");
	if (e._zod.def.checks?.length) throw Error(".merge() cannot be used on object schemas containing refinements. Use .safeExtend() instead.");
	let n = {};
	return zt(n, e, Reflect.ownKeys(j(e))), zt(n, t, Reflect.ownKeys(j(t))), N(e, M(e._zod.def, {
		shape: n,
		get catchall() {
			return t._zod.def.catchall;
		},
		checks: t._zod.def.checks ?? []
	}));
}
function cn(e, t, n, r = "partial") {
	let i = t._zod.def.checks;
	if (i && i.length > 0) throw Error(`.${r}() cannot be used on object schemas containing refinements`);
	let a = n ? new Set(tn(t, n)) : void 0, o = {};
	return zt(o, t, Reflect.ownKeys(j(t)), e && ((t, n) => a && !a.has(n) ? t : new e({
		type: "optional",
		innerType: t
	}))), N(t, M(t._zod.def, {
		shape: o,
		checks: []
	}));
}
function ln(e, t, n) {
	let r = n ? new Set(tn(t, n)) : void 0, i = {};
	return zt(i, t, Reflect.ownKeys(j(t)), (t, n) => r && !r.has(n) ? t : new e({
		type: "nonoptional",
		innerType: t
	})), N(t, M(t._zod.def, { shape: i }));
}
function F(e, t = 0) {
	if (e.aborted === !0) return !0;
	for (let n = t; n < e.issues.length; n++) if (e.issues[n]?.continue !== !0) return !0;
	return !1;
}
function un(e, t = 0) {
	if (e.aborted === !0) return !0;
	for (let n = t; n < e.issues.length; n++) if (e.issues[n]?.continue === !1) return !0;
	return !1;
}
function dn(e, t) {
	return t.map((t) => {
		var n;
		return (n = t).path ?? (n.path = []), t.path.unshift(e), t;
	});
}
function fn(e) {
	return typeof e == "string" ? e : e?.message;
}
function pn(e) {
	let t = [];
	for (let n of e ?? []) {
		let e = n._zod.def;
		if (!/_(length|size)$|_equals$/.test(e.check)) break;
		let r = e.maximum ?? e.length ?? e.size;
		r >= 0 && t.push([r, n]);
	}
	return t;
}
function mn(e, t, n) {
	var r;
	for (let i = t; i < e.length; i++) (r = e[i]).schema ?? (r.schema = n);
}
function I(e, t, n) {
	var r;
	let i = e.inst?._zod?.traits;
	i?.has("$ZodType") && (i.has("$ZodCheck") ? (r = e).schema ?? (r.schema = e.inst) : e.schema = e.inst);
	let a = e.schema === e.inst ? void 0 : e.schema?._zod.def?.error, o = e.message ? e.message : fn(e.inst?._zod.def?.error?.(e)) ?? fn(a?.(e)) ?? fn(t?.error?.(e)) ?? fn(n.customError?.(e)) ?? fn(n.localeError?.(e)) ?? "Invalid input", s = {};
	for (let t of Object.keys(e)) t !== "inst" && t !== "schema" && t !== "continue" && t !== "input" && t !== "__proto__" && (s[t] = e[t]);
	return s.path ??= [], s.message = o, t?.reportInput && (s.input = e.input), s;
}
var hn = /[\uD800-\uDBFF]/;
function gn(e) {
	let t = e.length;
	if (!hn.test(e)) return t;
	let n = t;
	for (let r = 0; r < t - 1; r++) (e.charCodeAt(r) & 64512) == 55296 && (e.charCodeAt(r + 1) & 64512) == 56320 && (n--, r++);
	return n;
}
function _n(e) {
	return Array.isArray(e) ? "array" : typeof e == "string" ? "string" : "unknown";
}
function vn(e) {
	let t = typeof e;
	switch (t) {
		case "number": return Number.isNaN(e) ? "nan" : "number";
		case "object": {
			if (e === null) return "null";
			if (Array.isArray(e)) return "array";
			let t = e;
			if (t && Object.getPrototypeOf(t) !== Object.prototype && "constructor" in t && t.constructor) return t.constructor.name;
		}
	}
	return t;
}
function yn(...e) {
	let [t, n, r] = e;
	return typeof t == "string" ? {
		message: t,
		code: "custom",
		input: n,
		inst: r
	} : { ...t };
}
function bn(e, t) {
	for (let n in t) {
		let r = Object.getOwnPropertyDescriptor(t, n);
		r.get ? Object.defineProperty(e, n, {
			...r,
			enumerable: !1
		}) : Cn(e, n, r.value);
	}
}
function L(e, t, n, r = !0) {
	return Object.defineProperty(e, t, {
		configurable: !0,
		writable: !0,
		enumerable: r,
		value: n
	}), n;
}
function xn(e, t, n) {
	return L(e, t, n, !1);
}
/* @__NO_SIDE_EFFECTS__ */
function Sn(e, t) {
	for (let n in e) {
		let r = e[n];
		Object.defineProperty(t, n, {
			configurable: !0,
			enumerable: !0,
			get() {
				return L(this, n, r(this));
			},
			set(e) {
				L(this, n, e);
			}
		});
	}
	return t;
}
function Cn(e, t, n) {
	Object.defineProperty(e, t, {
		configurable: !0,
		get() {
			return this == null ? n : L(this, t, n.bind(this));
		},
		set(e) {
			L(this, t, e);
		}
	});
}
function wn(e, t) {
	let n = Object.getPrototypeOf(e);
	return t in n ? void 0 : n;
}
var Tn, En = !1, Dn = {
	configurable: !0,
	get() {
		En = !0;
	}
};
function R(e, t, n) {
	let r = Object.getPrototypeOf(e._zod);
	t in r && Tn !== e._zod ? Tn = void 0 : (Tn = e._zod, Object.defineProperty(r, t, {
		configurable: !0,
		get() {
			Object.defineProperty(this, t, Dn);
			let e = En;
			En = !1;
			try {
				let r = n(this);
				return En ? delete this[t] : Object.defineProperty(this, t, {
					configurable: !0,
					writable: !0,
					value: r
				}), En ||= e, r;
			} catch (n) {
				throw delete this[t], En ||= e, n;
			}
		},
		set(e) {
			Object.defineProperty(this, t, {
				configurable: !0,
				writable: !0,
				value: e
			});
		}
	}));
}
function On(e, t, n, r) {
	let i = wn(e, t);
	i && Object.defineProperty(i, t, {
		configurable: !0,
		get() {
			let e = {
				configurable: !0,
				writable: !0,
				enumerable: r,
				value: void 0
			};
			return Object.defineProperty(this, t, e), e.value = n(this), Object.defineProperty(this, t, e), e.value;
		},
		set(e) {
			Object.defineProperty(this, t, {
				configurable: !0,
				writable: !0,
				enumerable: r,
				value: e
			});
		}
	});
}
var kn = "~constantCatch";
function An(e) {
	let t = () => e;
	return t[kn] = !0, t;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/core.js
var jn, Mn = {
	value: void 0,
	enumerable: !1
}, Nn = "captureStackTrace" in Error ? Error : null;
function Pn(e) {
	let t = Nn;
	if (t) {
		let n = t.stackTraceLimit;
		if (typeof n == "number") {
			try {
				t.stackTraceLimit = 0;
			} catch {
				return Nn = null, new e();
			}
			try {
				return new e();
			} finally {
				t.stackTraceLimit = n;
			}
		}
	}
	return new e();
}
/* @__NO_SIDE_EFFECTS__ */
function z(e, t, n, r) {
	function i(e) {
		this.def = e, this.constr = u, this.traits = /* @__PURE__ */ new Set();
	}
	i.prototype = {};
	let a = n, o = a && /* @__PURE__ */ new WeakSet();
	function s(n, r) {
		if (!n._zod) {
			Mn.value = new i(r);
			try {
				Object.defineProperty(n, "_zod", Mn);
			} finally {
				Mn.value = void 0;
			}
		} else if (n._zod.traits.has(e)) return;
		if (n._zod.traits.add(e), t(n, r), o) {
			let e = Object.getPrototypeOf(n), t = n._zod.constr.prototype, r = e;
			for (; r && r !== t;) r = Object.getPrototypeOf(r);
			let i = r ?? e;
			o.has(i) || (o.add(i), bn(i, a));
		}
		let s = u.prototype;
		for (let e in s) Object.prototype.hasOwnProperty.call(s, e) && (e in n || (n[e] = s[e].bind(n)));
	}
	let c = r?.Parent ?? Object;
	class l extends c {}
	Object.defineProperty(l, "name", { value: e });
	function u(e) {
		let t = r?.Parent ? Pn(l) : this;
		s(t, e);
		let n = t._zod.deferred;
		if (n) {
			for (let e of n) e();
			t._zod.deferred = void 0;
		}
		let i = globalThis.__zod_globalConfig?.postProcessor;
		return i && i(t), t;
	}
	return Object.defineProperty(u, "init", { value: s }), Object.defineProperty(u, Symbol.hasInstance, { value: (t) => r?.Parent && t instanceof r.Parent ? !0 : t?._zod?.traits?.has(e) }), Object.defineProperty(u, "name", { value: e }), u;
}
var B = class extends Error {
	constructor() {
		super("Encountered Promise during synchronous parse. Use .parseAsync() instead.");
	}
}, Fn = class extends Error {
	constructor(e) {
		super(`Encountered unidirectional transform during encode: ${e}`), this.name = "ZodEncodeError";
	}
};
(jn = globalThis).__zod_globalConfig ?? (jn.__zod_globalConfig = {});
var V = globalThis.__zod_globalConfig;
function H(e) {
	return e && Object.assign(V, e), V;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/errors.js
function In() {
	let e = this._zod;
	return e.message ??= JSON.stringify(e.def, jt, 2), e.message;
}
function Ln(e) {
	this._zod.message = e;
}
var Rn = {
	get: In,
	set: Ln,
	enumerable: !0,
	configurable: !0
}, zn = {
	value: void 0,
	enumerable: !1
}, Bn = /* @__PURE__ */ new WeakSet([Object.prototype, Error.prototype]), Vn = /* @__PURE__ */ z("$ZodError", (e, t) => {
	e.name = "$ZodError", zn.value = t, Object.defineProperty(e, "issues", zn), zn.value = void 0, Object.defineProperty(e, "message", Rn);
	let n = Object.getPrototypeOf(e);
	Bn.has(n) || (Bn.add(n), Object.defineProperty(n, "toString", {
		configurable: !0,
		enumerable: !1,
		get() {
			let e = () => this.message;
			return Object.defineProperty(this, "toString", {
				value: e,
				configurable: !0,
				writable: !0
			}), e;
		},
		set(e) {
			Object.defineProperty(this, "toString", {
				value: e,
				configurable: !0,
				writable: !0
			});
		}
	}));
});
function Hn(e, t, n) {
	return Object.prototype.hasOwnProperty.call(e, t) || (t === "__proto__" ? Object.defineProperty(e, t, {
		value: n(),
		writable: !0,
		enumerable: !0,
		configurable: !0
	}) : e[t] = n()), e[t];
}
function Un(e, t = (e) => e.message) {
	let n = {}, r = [];
	for (let i of e.issues) i.path.length > 0 ? Hn(n, i.path[0], () => []).push(t(i)) : r.push(t(i));
	return {
		formErrors: r,
		fieldErrors: n
	};
}
function Wn(e, t = (e) => e.message) {
	let n = { _errors: [] }, r = (e, i = []) => {
		for (let a of e.issues) if (a.code === "invalid_union" && a.errors.length) a.errors.map((e) => r({ issues: e }, [...i, ...a.path]));
		else if (a.code === "invalid_key") r({ issues: a.issues }, [...i, ...a.path]);
		else if (a.code === "invalid_element") r({ issues: a.issues }, [...i, ...a.path]);
		else {
			let e = [...i, ...a.path];
			if (e.length === 0) n._errors.push(t(a));
			else {
				let r = n, i = 0;
				for (; i < e.length;) {
					let n = e[i], o = i === e.length - 1;
					if (n === "_errors") {
						o && r._errors.push(t(a)), i++;
						continue;
					}
					Object.prototype.hasOwnProperty.call(r, n) || Object.defineProperty(r, n, {
						value: { _errors: [] },
						enumerable: !0,
						writable: !0,
						configurable: !0
					});
					let s = r[n];
					o && s._errors.push(t(a)), r = s, i++;
				}
			}
		}
	};
	return r(e), n;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/parse.js
function Gn(e, t) {
	return {
		callee: t?.callee ?? e,
		Err: t?.Err
	};
}
var Kn = (e) => {
	let t = (n, r, i, a) => {
		let o = i ? {
			...i,
			async: !1
		} : { async: !1 }, s = n._zod.run({
			value: r,
			issues: []
		}, o);
		if (s instanceof Promise) throw new B();
		if (s.issues.length) {
			let n = new ((a?.Err) ?? e)(s.issues.map((e) => I(e, o, H())));
			throw Ut(n, a?.callee ?? t), n;
		}
		return s.value;
	};
	return t;
}, qn = (e) => {
	let t = async (n, r, i, a) => {
		let o = i ? {
			...i,
			async: !0
		} : { async: !0 }, s = n._zod.run({
			value: r,
			issues: []
		}, o);
		if (s instanceof Promise && (s = await s), s.issues.length) {
			let n = new ((a?.Err) ?? e)(s.issues.map((e) => I(e, o, H())));
			throw Ut(n, a?.callee ?? t), n;
		}
		return s.value;
	};
	return t;
}, Jn = (e) => (t, n, r) => {
	let i = r ? {
		...r,
		async: !1
	} : { async: !1 }, a = t._zod.run({
		value: n,
		issues: []
	}, i);
	if (a instanceof Promise) throw new B();
	return a.issues.length ? Yn(e, a.issues, i) : {
		success: !0,
		data: a.value
	};
};
function Yn(e, t, n) {
	let r;
	return {
		success: !1,
		get error() {
			return r || (r = new e(t.map((e) => I(e, n, H()))), t = void 0, n = void 0), r;
		},
		set error(e) {
			r = e, t = void 0, n = void 0;
		}
	};
}
var Xn = (e) => async (t, n, r) => {
	let i = r ? {
		...r,
		async: !0
	} : { async: !0 }, a = t._zod.run({
		value: n,
		issues: []
	}, i);
	return a instanceof Promise && (a = await a), a.issues.length ? Yn(e, a.issues, i) : {
		success: !0,
		data: a.value
	};
}, Zn = /* @__PURE__ */ Symbol.for("zod.compile.invalid"), Qn = /* @__PURE__ */ Symbol.for("zod.compile.fallback"), $n = ((e, t, n) => {
	let r = e._zod.bag.validator;
	if (r !== void 0) {
		if (r(t) !== Zn) return !0;
		if (r.definite === !0 && n === void 0) return !1;
	}
	return er(e, t, n);
});
function er(e, t, n) {
	let r = n ? {
		...n,
		async: !1,
		abortEarly: !0
	} : {
		async: !1,
		abortEarly: !0
	}, i = e._zod.bag.fallbackRun, a;
	if (i ? (r[Qn] = !0, a = i({
		value: t,
		issues: []
	}, r)) : a = e._zod.run({
		value: t,
		issues: []
	}, r), a instanceof Promise) throw new B();
	return a.issues.length === 0;
}
var tr = async (e, t, n) => {
	let r = n ? {
		...n,
		async: !0,
		abortEarly: !0
	} : {
		async: !0,
		abortEarly: !0
	}, i = e._zod.run({
		value: t,
		issues: []
	}, r);
	return i instanceof Promise && (i = await i), i.issues.length === 0;
}, nr = (e) => {
	let t = Kn(e), n = (e, r, i, a) => {
		let o = i ? {
			...i,
			direction: "backward"
		} : { direction: "backward" };
		return t(e, r, o, Gn(n, a));
	};
	return n;
}, rr = (e) => {
	let t = Kn(e), n = (e, r, i, a) => t(e, r, i, Gn(n, a));
	return n;
}, ir = (e) => {
	let t = qn(e), n = async (e, r, i, a) => {
		let o = i ? {
			...i,
			direction: "backward"
		} : { direction: "backward" };
		return await t(e, r, o, Gn(n, a));
	};
	return n;
}, ar = (e) => {
	let t = qn(e), n = async (e, r, i, a) => await t(e, r, i, Gn(n, a));
	return n;
}, or = (e) => (t, n, r) => {
	let i = r ? {
		...r,
		direction: "backward"
	} : { direction: "backward" };
	return Jn(e)(t, n, i);
}, sr = (e) => (t, n, r) => Jn(e)(t, n, r), cr = (e) => async (t, n, r) => {
	let i = r ? {
		...r,
		direction: "backward"
	} : { direction: "backward" };
	return Xn(e)(t, n, i);
}, lr = (e) => async (t, n, r) => Xn(e)(t, n, r), ur = /^[cC][0-9a-z]{6,}$/, dr = /^[0-9a-z]+$/, fr = /^[0-7][0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{25}$/, pr = /^[0-9a-vA-V]{20}$/, mr = /^[A-Za-z0-9]{27}$/, hr = /^[a-zA-Z0-9_-]{21}$/;
function gr(e) {
	return RegExp(`^[a-zA-Z0-9_-]{${e}}$`);
}
var _r = /^P(?:(\d+W)|(?!.*W)(?=\d|T\d)(\d+Y)?(\d+M)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+([.,]\d+)?S)?)?)$/, vr = /^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$/, yr = (e) => e ? RegExp(`^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-${e}[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12})$`) : /^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$/, br = /^(?:[A-Za-z0-9_'+\-]+\.)*[A-Za-z0-9_'+\-]*[A-Za-z0-9_+-]@(?:[A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$/, xr = "^(?=[\\s\\S]*[\\p{Extended_Pictographic}\\p{Regional_Indicator}\\u20E3])[\\p{Extended_Pictographic}\\p{Emoji_Component}]+$";
function Sr() {
	return new RegExp(xr, "u");
}
var Cr = /^(?:(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\.){3}(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])$/, wr = /^(([0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|[0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|:((:[0-9a-fA-F]{1,4}){1,7}|:))$/, Tr = /^((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\/([0-9]|[1-2][0-9]|3[0-2])$/, Er = /^(([0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|[0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|:((:[0-9a-fA-F]{1,4}){1,7}|:))\/(12[0-8]|1[01][0-9]|[1-9]?[0-9])$/, Dr = /^$|^(?:[0-9a-zA-Z+/]{4})*(?:(?:[0-9a-zA-Z+/]{2}==)|(?:[0-9a-zA-Z+/]{3}=))?$/, Or = /^(?:[A-Za-z0-9_-]{4})*(?:[A-Za-z0-9_-]{2,3})?$/, kr = /^https?$/, Ar = /^\+[1-9]\d{6,14}$/, jr = "(?:(?:\\d\\d[2468][048]|\\d\\d[13579][26]|\\d\\d0[48]|[02468][048]00|[13579][26]00)-02-29|\\d{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\\d|30)|(?:02)-(?:0[1-9]|1\\d|2[0-8])))";
function Mr(e) {
	return RegExp(`^${e}$`);
}
var Nr = /*@__PURE__*/ Mr(jr);
function Pr(e) {
	let t = "(?:[01]\\d|2[0-3]):[0-5]\\d";
	return typeof e.precision == "number" ? e.precision === -1 ? `${t}` : e.precision === 0 ? `${t}:[0-5]\\d` : `${t}:[0-5]\\d\\.\\d{${e.precision}}` : e.seconds ? `${t}:[0-5]\\d(?:\\.\\d+)?` : `${t}(?::[0-5]\\d(?:\\.\\d+)?)?`;
}
function Fr(e) {
	return RegExp(`^${Pr(e)}$`);
}
function Ir(e) {
	let t = ["Z"];
	e.offset && t.push("([+-](?:[01]\\d|2[0-3]):[0-5]\\d)");
	let n = `${Pr({
		precision: e.precision,
		seconds: !0
	})}(?:${t.join("|")})`, r = e.local ? `${n}|${Pr({ precision: e.precision })}` : n;
	return RegExp(`^${jr}T(?:${r})$`);
}
var Lr = /^[\s\S]{0,}$/, Rr = /^-?\d+$/, zr = /^-?\d+(?:\.\d+)?$/, Br = /^(?:true|false)$/i, Vr = /^[^A-Z]*$/, Hr = /^[^a-z]*$/, U = /*@__PURE__*/ z("$ZodCheck", (e, t) => {
	var n;
	e._zod ??= {}, e._zod.def = t, (n = e._zod).onattach ?? (n.onattach = []);
}), Ur = (e) => {
	let t = e.value;
	return !Pt(t) && t.length !== void 0;
}, Wr = /*@__PURE__*/ z("$ZodCheckMaxLength", (e, t) => {
	var n;
	U.init(e, t), (n = e._zod.def).when ?? (n.when = Ur), e._zod.check = (n) => {
		let r = n.value, i = r.length;
		if ((typeof r == "string" && i > t.maximum ? gn(r) : i) <= t.maximum) return;
		let a = _n(r);
		n.issues.push({
			origin: a,
			code: "too_big",
			maximum: t.maximum,
			inclusive: !0,
			input: r,
			inst: e,
			continue: !t.abort
		});
	};
}), Gr = /*@__PURE__*/ z("$ZodCheckMinLength", (e, t) => {
	var n;
	U.init(e, t), (n = e._zod.def).when ?? (n.when = Ur), e._zod.check = (n) => {
		let r = n.value, i = r.length;
		if ((typeof r == "string" && i >= t.minimum && i < t.minimum * 2 ? gn(r) : i) >= t.minimum) return;
		let a = _n(r);
		n.issues.push({
			origin: a,
			code: "too_small",
			minimum: t.minimum,
			inclusive: !0,
			input: r,
			inst: e,
			continue: !t.abort
		});
	};
}), Kr = /*@__PURE__*/ z("$ZodCheckLengthEquals", (e, t) => {
	var n;
	U.init(e, t), (n = e._zod.def).when ?? (n.when = Ur), e._zod.check = (n) => {
		let r = n.value, i = r.length, a = typeof r == "string" && i >= t.length && i <= t.length * 2 ? gn(r) : i;
		if (a === t.length) return;
		let o = _n(r), s = a > t.length;
		n.issues.push({
			origin: o,
			...s ? {
				code: "too_big",
				maximum: t.length
			} : {
				code: "too_small",
				minimum: t.length
			},
			inclusive: !0,
			exact: !0,
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), qr = /*@__PURE__*/ z("$ZodCheckStringFormat", (e, t) => {
	var n, r;
	U.init(e, t), t.pattern ? (n = e._zod).check ?? (n.check = (n) => {
		t.pattern.lastIndex = 0, t.pattern.test(n.value) || n.issues.push({
			origin: "string",
			code: "invalid_format",
			format: t.format,
			input: n.value,
			...t.pattern ? { pattern: t.pattern.toString() } : {},
			inst: e,
			continue: !t.abort
		});
	}) : (r = e._zod).check ?? (r.check = () => {});
}), Jr = /*@__PURE__*/ z("$ZodCheckRegex", (e, t) => {
	qr.init(e, t), e._zod.check = (n) => {
		t.pattern.lastIndex = 0, t.pattern.test(n.value) || n.issues.push({
			origin: "string",
			code: "invalid_format",
			format: "regex",
			input: n.value,
			pattern: t.pattern.toString(),
			inst: e,
			continue: !t.abort
		});
	};
}), Yr = /*@__PURE__*/ z("$ZodCheckLowerCase", (e, t) => {
	t.pattern ??= Vr, qr.init(e, t);
}), Xr = /*@__PURE__*/ z("$ZodCheckUpperCase", (e, t) => {
	t.pattern ??= Hr, qr.init(e, t);
}), Zr = /*@__PURE__*/ z("$ZodCheckIncludes", (e, t) => {
	U.init(e, t);
	let n = Yt(t.includes);
	t.pattern = new RegExp(typeof t.position == "number" ? `^.{${t.position},}${n}` : n), e._zod.check = (n) => {
		n.value.includes(t.includes, t.position) || n.issues.push({
			origin: "string",
			code: "invalid_format",
			format: "includes",
			includes: t.includes,
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), Qr = /*@__PURE__*/ z("$ZodCheckStartsWith", (e, t) => {
	U.init(e, t);
	let n = RegExp(`^${Yt(t.prefix)}.*`);
	t.pattern ??= n, e._zod.check = (n) => {
		n.value.startsWith(t.prefix) || n.issues.push({
			origin: "string",
			code: "invalid_format",
			format: "starts_with",
			prefix: t.prefix,
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), $r = /*@__PURE__*/ z("$ZodCheckEndsWith", (e, t) => {
	U.init(e, t);
	let n = RegExp(`.*${Yt(t.suffix)}$`);
	t.pattern ??= n, e._zod.check = (n) => {
		n.value.endsWith(t.suffix) || n.issues.push({
			origin: "string",
			code: "invalid_format",
			format: "ends_with",
			suffix: t.suffix,
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), ei = /*@__PURE__*/ z("$ZodCheckOverwrite", (e, t) => {
	U.init(e, t), e._zod.check = (e) => {
		e.value = t.tx(e.value);
	};
}), ti = class {
	constructor(e = [], t = {}) {
		this.content = [], this.indent = 0, this.args = e, this.closed = t;
	}
	indented(e) {
		this.indent += 1;
		try {
			e(this);
		} finally {
			--this.indent;
		}
	}
	write(e) {
		if (typeof e == "function") {
			e(this, { execution: "sync" }), e(this, { execution: "async" });
			return;
		}
		let t = e.split("\n").filter((e) => e), n = Math.min(...t.map((e) => e.length - e.trimStart().length)), r = t.map((e) => e.slice(n)).map((e) => " ".repeat(this.indent * 2) + e);
		for (let e of r) this.content.push(e);
	}
	compile() {
		let e = Function, t = this?.content ?? [""];
		return new e(...Object.keys(this.closed), `return function (${this.args.join(", ")}) {
${t.join("\n")}
};`)(...Object.values(this.closed));
	}
}, ni = {
	major: 4,
	minor: 6,
	patch: 7
}, W = /*@__PURE__*/ z("$ZodType", (e, t) => {
	var n;
	e ??= {}, e._zod.def = t, e._zod.bag = e._zod.bag || {}, e._zod.version = ni;
	let r = e._zod.def.checks, i = e._zod.traits.has("$ZodCheck") ? [e, ...r ?? []] : r?.length ? [...r] : [];
	for (let t of i) for (let n of t._zod.onattach) n(e);
	if (i.length === 0) (n = e._zod).deferred ?? (n.deferred = []), e._zod.deferred?.push(() => {
		e._zod.run = e._zod.parse;
	});
	else {
		let t = (t, n, r) => {
			if (t.memo) return t;
			let i = F(t), a;
			for (let o of n) {
				if (o._zod.def.when) {
					if (un(t) || !o._zod.def.when(t)) continue;
				} else if (i) continue;
				let n = t.issues.length, s = o._zod.check(t);
				if (s instanceof Promise && r?.async === !1) throw new B();
				if (a || s instanceof Promise) a = (a ?? Promise.resolve()).then(async () => {
					await s, t.issues.length !== n && (mn(t.issues, n, e), i ||= F(t, n));
				});
				else {
					if (t.issues.length === n) continue;
					mn(t.issues, n, e), i ||= F(t, n);
				}
			}
			return a ? a.then(() => t) : t;
		}, n = (n, r, a) => {
			if (F(n)) return n.aborted = !0, n;
			let o = t(r, i, a);
			if (o instanceof Promise) {
				if (a.async === !1) throw new B();
				return o.then((t) => e._zod.parse(t, a));
			}
			return e._zod.parse(o, a);
		};
		e._zod.run = (r, a) => {
			if (a.skipChecks) return e._zod.parse(r, a);
			if (a.direction === "backward") {
				let t = e._zod.parse({
					value: r.value,
					issues: []
				}, {
					...a,
					skipChecks: !0
				});
				return t instanceof Promise ? t.then((e) => n(e, r, a)) : n(t, r, a);
			}
			let o = e._zod.parse(r, a);
			if (o instanceof Promise) {
				if (a.async === !1) throw new B();
				return o.then((e) => t(e, i, a));
			}
			return t(o, i, a);
		};
	}
}, {
	get "~standard"() {
		return xn(this, "~standard", ai(this));
	},
	set "~standard"(e) {
		L(this, "~standard", e);
	}
}), ri = (e, t) => e.issues.length ? { issues: e.issues.map((e) => I(e, t, H())) } : { value: e.value };
async function ii(e, t) {
	let n = { async: !0 };
	return ri(await e._zod.run({
		value: t,
		issues: []
	}, n), n);
}
function ai(e) {
	return {
		validate: (t) => {
			let n = { async: !1 };
			try {
				let r = e._zod.run({
					value: t,
					issues: []
				}, n);
				if (!(r instanceof Promise)) return ri(r, n);
			} catch {}
			return ii(e, t);
		},
		vendor: "zod",
		version: 1
	};
}
var oi = /*@__PURE__*/ z("$ZodString", (e, t) => {
	W.init(e, t), e._zod.pattern = t.pattern ?? Lr, e._zod.parse = (n, r) => {
		if (t.coerce) try {
			n.value = String(n.value);
		} catch {}
		return typeof n.value == "string" || n.issues.push({
			expected: "string",
			code: "invalid_type",
			input: n.value,
			inst: e
		}), n;
	};
}), G = /*@__PURE__*/ z("$ZodStringFormat", (e, t) => {
	qr.init(e, t), oi.init(e, t);
}), si = /*@__PURE__*/ z("$ZodGUID", (e, t) => {
	t.pattern ??= vr, G.init(e, t);
}), ci = /*@__PURE__*/ z("$ZodUUID", (e, t) => {
	if (t.version) {
		let e = {
			v1: 1,
			v2: 2,
			v3: 3,
			v4: 4,
			v5: 5,
			v6: 6,
			v7: 7,
			v8: 8
		}[t.version];
		if (e === void 0) throw Error(`Invalid UUID version: "${t.version}"`);
		t.pattern ??= yr(e);
	} else t.pattern ??= yr();
	G.init(e, t);
}), li = /*@__PURE__*/ z("$ZodEmail", (e, t) => {
	t.pattern ??= br, G.init(e, t);
});
function ui(e) {
	try {
		return typeof URL < "u" && typeof URL.canParse == "function" ? URL.canParse(e) : (new URL(e), !0);
	} catch {
		return !1;
	}
}
function di(e, t) {
	return !("normalize" in t) && !("hostname" in t) && !("protocol" in t) ? ui(e) || 2 : fi(e, t);
}
function fi(e, t) {
	if (!t.normalize && t.protocol?.source === kr.source && !/^https?:\/\//i.test(e)) return 1;
	try {
		if (typeof URL < "u") {
			let t = URL;
			if (typeof t.parse == "function") return t.parse(e) ?? 2;
		}
		return new URL(e);
	} catch {
		return 2;
	}
}
var pi = /[\t\n\r]/g;
function mi(e) {
	return e.replace(pi, "");
}
function hi(e, t) {
	return t.lastIndex = 0, t.test(e.hostname);
}
function gi(e, t) {
	return t.lastIndex = 0, t.test(e.protocol.endsWith(":") ? e.protocol.slice(0, -1) : e.protocol);
}
var _i = /*@__PURE__*/ z("$ZodURL", (e, t) => {
	G.init(e, t), e._zod.check = (n) => {
		try {
			let r = n.value.trim(), i = di(r, t);
			if (i === 1) {
				n.issues.push({
					code: "invalid_format",
					format: "url",
					note: "Invalid URL format",
					input: n.value,
					inst: e,
					continue: !t.abort
				});
				return;
			}
			if (i === 2) {
				n.issues.push({
					code: "invalid_format",
					format: "url",
					input: n.value,
					inst: e,
					continue: !t.abort
				});
				return;
			}
			if (i === !0) {
				n.value = mi(r);
				return;
			}
			t.hostname && !hi(i, t.hostname) && n.issues.push({
				code: "invalid_format",
				format: "url",
				note: "Invalid hostname",
				pattern: t.hostname.source,
				input: n.value,
				inst: e,
				continue: !t.abort
			}), t.protocol && !gi(i, t.protocol) && n.issues.push({
				code: "invalid_format",
				format: "url",
				note: "Invalid protocol",
				pattern: t.protocol.source,
				input: n.value,
				inst: e,
				continue: !t.abort
			}), n.value = t.normalize ? i.href : mi(r);
			return;
		} catch {
			n.issues.push({
				code: "invalid_format",
				format: "url",
				input: n.value,
				inst: e,
				continue: !t.abort
			});
		}
	};
}), vi = /*@__PURE__*/ z("$ZodEmoji", (e, t) => {
	t.pattern ??= Sr(), G.init(e, t);
}), yi = /*@__PURE__*/ z("$ZodNanoID", (e, t) => {
	if (t.length !== void 0 && (!Number.isInteger(t.length) || t.length < 1)) throw Error(`Invalid nanoid length: ${t.length}`);
	t.pattern ??= t.length === void 0 ? hr : gr(t.length), G.init(e, t);
}), bi = /*@__PURE__*/ z("$ZodCUID", (e, t) => {
	t.pattern ??= ur, G.init(e, t);
}), xi = /*@__PURE__*/ z("$ZodCUID2", (e, t) => {
	t.pattern ??= dr, G.init(e, t);
}), Si = /*@__PURE__*/ z("$ZodULID", (e, t) => {
	t.pattern ??= fr, G.init(e, t);
}), Ci = /*@__PURE__*/ z("$ZodXID", (e, t) => {
	t.pattern ??= pr, G.init(e, t);
}), wi = /*@__PURE__*/ z("$ZodKSUID", (e, t) => {
	t.pattern ??= mr, G.init(e, t);
}), Ti = /*@__PURE__*/ z("$ZodISODateTime", (e, t) => {
	t.pattern ??= Ir(t), G.init(e, t);
}), Ei = /*@__PURE__*/ z("$ZodISODate", (e, t) => {
	t.pattern ??= Nr, G.init(e, t);
}), Di = /*@__PURE__*/ z("$ZodISOTime", (e, t) => {
	t.pattern ??= Fr(t), G.init(e, t);
}), Oi = /*@__PURE__*/ z("$ZodISODuration", (e, t) => {
	t.pattern ??= _r, G.init(e, t);
}), ki = /*@__PURE__*/ z("$ZodIPv4", (e, t) => {
	t.pattern ??= Cr, G.init(e, t);
}), Ai = /^[0-9a-fA-F:.]+$/;
function ji(e) {
	return Ai.test(e) ? ui(`http://[${e}]`) : !1;
}
var Mi = /*@__PURE__*/ z("$ZodIPv6", (e, t) => {
	t.pattern ??= wr, G.init(e, t), e._zod.check = (n) => {
		ji(n.value) || n.issues.push({
			code: "invalid_format",
			format: "ipv6",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), Ni = /*@__PURE__*/ z("$ZodCIDRv4", (e, t) => {
	t.pattern ??= Tr, G.init(e, t);
});
function Pi(e) {
	let t = e.split("/");
	if (t.length !== 2) return !1;
	let [n, r] = t;
	if (!r) return !1;
	let i = Number(r);
	return `${i}` !== r || i < 0 || i > 128 ? !1 : ji(n);
}
var Fi = /*@__PURE__*/ z("$ZodCIDRv6", (e, t) => {
	t.pattern ??= Er, G.init(e, t), e._zod.check = (n) => {
		Pi(n.value) || n.issues.push({
			code: "invalid_format",
			format: "cidrv6",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
});
function Ii(e) {
	if (e === "") return !0;
	if (/\s/.test(e) || e.length % 4 != 0) return !1;
	try {
		return atob(e), !0;
	} catch {
		return !1;
	}
}
var Li = /^[0-9a-zA-Z+/]*={0,2}$/, Ri = /*@__PURE__*/ z("$ZodBase64", (e, t) => {
	t.pattern ??= Li, G.init(e, t), e._zod.check = (n) => {
		Ii(n.value) || n.issues.push({
			code: "invalid_format",
			format: "base64",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), zi = /^[A-Za-z0-9_-]*$/;
function Bi(e) {
	if (!zi.test(e)) return !1;
	let t = e.replace(/[-_]/g, (e) => e === "-" ? "+" : "/");
	return Ii(t.padEnd(Math.ceil(t.length / 4) * 4, "="));
}
var Vi = /*@__PURE__*/ z("$ZodBase64URL", (e, t) => {
	t.pattern ??= zi, G.init(e, t), e._zod.check = (n) => {
		Bi(n.value) || n.issues.push({
			code: "invalid_format",
			format: "base64url",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), Hi = /*@__PURE__*/ z("$ZodE164", (e, t) => {
	t.pattern ??= Ar, G.init(e, t);
});
function Ui(e, t = null) {
	try {
		let n = e.split(".");
		if (n.length !== 3) return !1;
		let [r] = n;
		if (!r) return !1;
		let i = JSON.parse(atob(r));
		return !("typ" in i && i?.typ !== "JWT" || !i.alg || t && (!("alg" in i) || i.alg !== t));
	} catch {
		return !1;
	}
}
var Wi = /*@__PURE__*/ z("$ZodJWT", (e, t) => {
	G.init(e, t), e._zod.check = (n) => {
		Ui(n.value, t.alg) || n.issues.push({
			code: "invalid_format",
			format: "jwt",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), Gi = /*@__PURE__*/ z("$ZodBoolean", (e, t) => {
	W.init(e, t), e._zod.pattern = Br, e._zod.parse = (n, r) => {
		if (t.coerce) try {
			n.value = !!n.value;
		} catch {}
		let i = n.value;
		return typeof i == "boolean" || n.issues.push({
			expected: "boolean",
			code: "invalid_type",
			input: i,
			inst: e
		}), n;
	};
}), Ki = /*@__PURE__*/ z("$ZodUnknown", (e, t) => {
	W.init(e, t), e._zod.parse = (e) => e;
}), qi = /*@__PURE__*/ z("$ZodNever", (e, t) => {
	W.init(e, t), e._zod.parse = (t, n) => (t.issues.push({
		expected: "never",
		code: "invalid_type",
		input: t.value,
		inst: e
	}), t);
});
function Ji(e, t) {
	let n = pn(e._zod.def.checks);
	if (!n.length) return;
	let r = Math.min(...n.map((e) => e[0])), i = e._zod.parse;
	e._zod.parse = (n, a) => {
		let o = t(n.value);
		if (o > r && !a?.skipChecks && a?.direction !== "backward") {
			for (let [t, r] of pn(e._zod.def.checks)) if (o > t && r._zod.def.when(n)) {
				let t = n.issues.length;
				return r._zod.check(n), n.issues[t].continue = !1, mn(n.issues, t, e), n;
			}
		}
		return i(n, a);
	};
}
var Yi = (e) => Array.isArray(e) ? e.length : -1;
function Xi(e, t, n) {
	e.issues.length && t.issues.push(...dn(n, e.issues)), t.value[n] = e.value;
}
var Zi = /*@__PURE__*/ z("$ZodArray", (e, t) => {
	W.init(e, t);
	let n = V.memoizer;
	n?.attach(e), e._zod.parse = (r, i) => {
		let a = r.value;
		if (!Array.isArray(a)) return r.issues.push({
			expected: "array",
			code: "invalid_type",
			input: a,
			inst: e
		}), r;
		r.value = n ? n.alloc(e, r, Array(a.length), i) : Array(a.length);
		let o = [], s = i?.abortEarly;
		for (let e = 0; e < a.length; e++) {
			let n = a[e], c = t.element._zod.run({
				value: n,
				issues: []
			}, i);
			if (c instanceof Promise) o.push(c.then((t) => Xi(t, r, e)));
			else if (Xi(c, r, e), s && c.issues.length !== 0 && F(c)) break;
		}
		return o.length ? Promise.all(o).then(() => r) : r;
	}, Ji(e, Yi);
});
function Qi(e, t, n, r, i, a) {
	let o = n in r, s = a === "optional";
	if (o || !s || i !== "optional") {
		if (e.issues.length) {
			if (i !== void 0 && s && !o) return;
			t.issues.push(...dn(n, e.issues));
		}
		!o && i === void 0 ? e.issues.length || t.issues.push({
			code: "invalid_type",
			expected: "nonoptional",
			input: void 0,
			path: [n]
		}) : e.value === void 0 ? (o || i === "defaulted" && !s) && (t.value[n] = void 0) : t.value[n] = e.value;
	}
}
var $i = [];
function ea(e) {
	let t = Object.keys(e.shape), n = Object.getOwnPropertySymbols(e.shape), r = n.length ? n : $i, i = r.length ? [...t, ...r] : t;
	for (let t of i) if (!e.shape?.[t]?._zod?.traits?.has("$ZodType")) throw Error(`Invalid element at key "${String(t)}": expected a Zod schema`);
	let a = Zt(e.shape);
	return {
		...e,
		allKeys: i,
		symbolKeys: r,
		keySet: new Set(t),
		numKeys: t.length,
		optionalKeys: new Set(a)
	};
}
function ta(e, t, n, r, i, a, o) {
	let s = [], c = i.keySet, l = i.catchall._zod, u = l.def.type, d = l.optin, f = l.optout, p = 0;
	for (let i in t) {
		if (o && n.issues.length !== p) {
			if (F(n, p)) break;
			p = n.issues.length;
		}
		if (c.has(i)) continue;
		if (i === "__proto__") {
			u === "never" && s.push(i);
			continue;
		}
		if (u === "never") {
			s.push(i);
			continue;
		}
		let a = l.run({
			value: t[i],
			issues: []
		}, r);
		a instanceof Promise ? e.push(a.then((e) => Qi(e, n, i, t, d, f))) : Qi(a, n, i, t, d, f);
	}
	return s.length && n.issues.push({
		code: "unrecognized_keys",
		keys: s,
		input: t,
		inst: a,
		continue: !0
	}), e.length ? Promise.all(e).then(() => n) : n;
}
var na = /*@__PURE__*/ z("$ZodObject", (e, t) => {
	W.init(e, t);
	let n = Object.getOwnPropertyDescriptor(t, "shape"), r = n?.get ? n.get.raw : t.shape ?? {};
	if (r) {
		let e = () => {
			let n = { ...r };
			return Object.defineProperty(t, "shape", { value: n }), e.raw = n, n;
		};
		e.raw = r, Object.defineProperty(t, "shape", { get: e });
	}
	let i = Nt(() => ea(t));
	R(e, "propValues", (e) => {
		let t = e.def.shape, n = {};
		for (let e in t) {
			let r = t[e]._zod;
			if (r.values) {
				Object.prototype.hasOwnProperty.call(n, e) || A(n, e, /* @__PURE__ */ new Set());
				for (let t of r.values) n[e].add(t);
				r.optin !== void 0 && n[e].add(void 0);
			}
		}
		return n;
	});
	let a = Wt, o = t.catchall, s, c = V.memoizer;
	c?.attach(e), e._zod.parse = (t, n) => {
		s ??= i.value;
		let r = t.value;
		if (!a(r)) return t.issues.push({
			expected: "object",
			code: "invalid_type",
			input: r,
			inst: e
		}), t;
		t.value = c ? c.alloc(e, t, {}, n) : {};
		let l = [], u = s.shape, d = n?.abortEarly, f = t.issues.length;
		for (let e of s.allKeys) {
			if (d && t.issues.length !== f) {
				if (F(t, f)) break;
				f = t.issues.length;
			}
			if (e === "__proto__") continue;
			let i = u[e], a = i._zod.optin, o = i._zod.optout, s = i._zod.run({
				value: r[e],
				issues: []
			}, n);
			s instanceof Promise ? l.push(s.then((n) => Qi(n, t, e, r, a, o))) : Qi(s, t, e, r, a, o);
		}
		return o ? ta(l, r, t, n, i.value, e, d === !0) : l.length ? Promise.all(l).then(() => t) : t;
	};
}), ra = /*@__PURE__*/ z("$ZodObjectJIT", (e, t) => {
	na.init(e, t);
	let n = e._zod.parse, r = Nt(() => ea(t)), i = V.memoizer, a = (t) => {
		let n = r.value, a = n.symbolKeys, o = new ti(["payload", "ctx"], {
			shape: t,
			inst: e,
			memo: i,
			syms: a
		}), s = (e) => `shape[${e}]._zod.run({ value: input[${e}], issues: [] }, ctx)`, c = (e, t) => `
          let ${e}_ab = false;
          for (let i = 0; i < ${e}.issues.length; i++) {
            const iss = ${e}.issues[i];
            iss.path = iss.path ? [${t}, ...iss.path] : [${t}];
            payload.issues.push(iss);
            if (iss.continue !== true) ${e}_ab = true;
          }
          if (${e}_ab && ctx && ctx.abortEarly) {
            payload.value = newResult;
            return payload;
          }`;
		o.write("const input = payload.value;");
		let l = Object.create(null), u = 0;
		for (let e of n.allKeys) l[e] = `key_${u++}`;
		o.write(i ? "const newResult = memo.alloc(inst, payload, {}, ctx);" : "const newResult = {};");
		for (let e of n.allKeys) {
			if (e === "__proto__") continue;
			let n = l[e], r = typeof e == "symbol" ? `syms[${a.indexOf(e)}]` : Vt(e), i = `${r} in input`, u = t[e], d = u?._zod?.optin, f = d !== void 0, p = u?._zod?.optout === "optional";
			if (o.write(`const ${n} = ${s(r)};`), f && p) {
				let e = d === "optional" ? `${n}_present` : `${n}.value !== undefined || ${n}_present`;
				o.write(`
        const ${n}_present = ${i};
        if (!${n}.issues.length || ${n}_present) {
          if (${n}.issues.length) {${c(n, r)}
          }

          if (${e}) {
            newResult[${r}] = ${n}.value;
          }
        }

      `);
			} else f ? (o.write(`
        if (${n}.issues.length) {${c(n, r)}
        }
      `), d === "defaulted" ? o.write(`newResult[${r}] = ${n}.value;`) : o.write(`
        if (${n}.value !== undefined || ${i}) {
          newResult[${r}] = ${n}.value;
        }
      `)) : o.write(`
        const ${n}_present = ${i};
        if (${n}.issues.length) {${c(n, r)}
        }
        if (!${n}_present && !${n}.issues.length) {
          payload.issues.push({
            code: "invalid_type",
            expected: "nonoptional",
            input: undefined,
            path: [${r}]
          });
          if (ctx && ctx.abortEarly) {
            payload.value = newResult;
            return payload;
          }
        }

        if (${n}_present) {
          newResult[${r}] = ${n}.value;
        }

      `);
		}
		return o.write("payload.value = newResult;"), o.write("return payload;"), o.compile();
	}, o, s = Wt, c = !V.jitless, l = c && Gt.value, u = t.catchall, d;
	e._zod.parse = (i, f) => {
		d ??= r.value;
		let p = i.value;
		return s(p) ? c && l && f?.async === !1 && f.jitless !== !0 ? (o ||= a(t.shape), i = o(i, f), u ? ta([], p, i, f, d, e, f?.abortEarly === !0) : i) : n(i, f) : (i.issues.push({
			expected: "object",
			code: "invalid_type",
			input: p,
			inst: e
		}), i);
	};
});
function ia(e, t, n, r) {
	for (let n of e) if (n.issues.length === 0) return t.value = n.value, t;
	let i = e.filter((e) => !F(e));
	return i.length === 1 ? (t.value = i[0].value, i[0]) : (t.issues.push({
		code: "invalid_union",
		input: t.value,
		inst: n,
		errors: e.map((e) => e.issues.map((e) => I(e, r, H())))
	}), t);
}
var aa = /*@__PURE__*/ z("$ZodUnion", (e, t) => {
	W.init(e, t), R(e, "optin", (e) => e.def.options.some((e) => e._zod.optin === "defaulted") ? "defaulted" : e.def.options.some((e) => e._zod.optin !== void 0) ? "optional" : void 0), R(e, "optout", (e) => e.def.options.some((e) => e._zod.optout === "optional") ? "optional" : void 0), R(e, "values", (e) => {
		if (e.def.options.every((e) => e._zod.values)) return new Set(e.def.options.flatMap((e) => Array.from(e._zod.values)));
	}), R(e, "pattern", (e) => {
		if (e.def.options.every((e) => e._zod.pattern)) {
			let t = e.def.options.map((e) => e._zod.pattern);
			return RegExp(`^(${t.map((e) => Ft(e.source)).join("|")})$`);
		}
	});
	let n = t.options.length === 1 ? t.options[0]._zod.run : null;
	e._zod.parse = (r, i) => {
		if (n) return n(r, i);
		let a = !1, o = [];
		for (let e of t.options) {
			let t = e._zod.run({
				value: r.value,
				issues: []
			}, i);
			if (t instanceof Promise) o.push(t), a = !0;
			else {
				if (t.issues.length === 0) return t;
				o.push(t);
			}
		}
		return a ? Promise.all(o).then((t) => ia(t, r, e, i)) : ia(o, r, e, i);
	};
}), oa = /*@__PURE__*/ z("$ZodIntersection", (e, t) => {
	W.init(e, t), e._zod.parse = (e, n) => {
		let r = e.value, i = t.left._zod.run({
			value: r,
			issues: []
		}, n), a = t.right._zod.run({
			value: r,
			issues: []
		}, n);
		return i instanceof Promise || a instanceof Promise ? Promise.all([i, a]).then(([t, n]) => ca(e, t, n)) : ca(e, i, a);
	};
});
function sa(e, t) {
	if (e === t || e instanceof Date && t instanceof Date && +e == +t) return {
		valid: !0,
		data: e
	};
	if (Kt(e) && Kt(t)) {
		let n = Object.keys(t), r = Object.keys(e).filter((e) => n.indexOf(e) !== -1), i = {
			...e,
			...t
		};
		Object.prototype.hasOwnProperty.call(i, "__proto__") && delete i.__proto__;
		for (let n of r) {
			if (n === "__proto__") continue;
			let r = sa(e[n], t[n]);
			if (!r.valid) return {
				valid: !1,
				mergeErrorPath: [n, ...r.mergeErrorPath]
			};
			i[n] = r.data;
		}
		return {
			valid: !0,
			data: i
		};
	}
	if (Array.isArray(e) && Array.isArray(t)) {
		if (e.length !== t.length) return {
			valid: !1,
			mergeErrorPath: []
		};
		let n = [];
		for (let r = 0; r < e.length; r++) {
			let i = sa(e[r], t[r]);
			if (!i.valid) return {
				valid: !1,
				mergeErrorPath: [r, ...i.mergeErrorPath]
			};
			n.push(i.data);
		}
		return {
			valid: !0,
			data: n
		};
	}
	return {
		valid: !1,
		mergeErrorPath: []
	};
}
function ca(e, t, n) {
	let r = /* @__PURE__ */ new Map(), i, a = /* @__PURE__ */ new Map(), o = (e, t) => {
		let n;
		if (e.code === "unrecognized_keys" && !e.path?.length) i ??= e, n = e.keys;
		else if (e.code === "invalid_key" && e.origin === "record" && e.path?.length === 1) {
			let t = String(e.path[0]);
			a.has(t) || a.set(t, e), n = [t];
		} else return !1;
		for (let e of n) r.has(e) || r.set(e, {}), r.get(e)[t] = !0;
		return !0;
	};
	for (let n of t.issues) o(n, "l") || e.issues.push(n);
	for (let t of n.issues) o(t, "r") || e.issues.push(t);
	let s = [...r].filter(([, e]) => e.l && e.r).map(([e]) => e);
	if (s.length) {
		let t = i ? s.filter((e) => i.keys.includes(e)) : [];
		t.length && e.issues.push({
			...i,
			keys: t
		});
		for (let n of s) !t.includes(n) && a.has(n) && e.issues.push(a.get(n));
	}
	let c = sa(t.value, n.value);
	if (!c.valid) {
		if (F(e)) return e;
		throw Error(`Unmergable intersection. Error path: ${JSON.stringify(c.mergeErrorPath)}`);
	}
	return e.value = c.data, e;
}
var la = /*@__PURE__*/ z("$ZodRecord", (e, t) => {
	W.init(e, t);
	let n = V.memoizer;
	n?.attach(e), e._zod.parse = (r, i) => {
		let a = r.value;
		if (!Kt(a)) return r.issues.push({
			expected: "record",
			code: "invalid_type",
			input: a,
			inst: e
		}), r;
		let o = [], s = t.keyType._zod.values;
		if (s && !t.partial) {
			r.value = n ? n.alloc(e, r, {}, i) : {};
			let c = /* @__PURE__ */ new Set();
			for (let n of s) if (typeof n == "string" || typeof n == "number" || typeof n == "symbol") {
				if (c.add(typeof n == "number" ? n.toString() : n), n === "__proto__") continue;
				let s = t.keyType._zod.run({
					value: n,
					issues: []
				}, i);
				if (s instanceof Promise) throw Error("Async schemas not supported in object keys currently");
				if (s.issues.length) {
					r.issues.push({
						code: "invalid_key",
						origin: "record",
						issues: s.issues.map((e) => I(e, i, H())),
						input: n,
						path: [n],
						inst: e
					});
					continue;
				}
				let l = s.value;
				if (l === "__proto__") continue;
				let u = t.valueType._zod.run({
					value: a[n],
					issues: []
				}, i);
				u instanceof Promise ? o.push(u.then((e) => {
					e.issues.length && r.issues.push(...dn(n, e.issues)), r.value[l] = e.value;
				})) : (u.issues.length && r.issues.push(...dn(n, u.issues)), r.value[l] = u.value);
			}
			let l;
			for (let e in a) if (!c.has(e)) {
				if (t.mode === "loose") {
					if (e === "__proto__") continue;
					r.value[e] = a[e];
				} else l ??= [], l.push(e);
			}
			l && l.length > 0 && r.issues.push({
				code: "unrecognized_keys",
				input: a,
				inst: e,
				keys: l,
				continue: !0
			});
		} else {
			r.value = n ? n.alloc(e, r, {}, i) : {};
			let c;
			for (let n of Reflect.ownKeys(a)) {
				if (n === "__proto__" || !Object.prototype.propertyIsEnumerable.call(a, n)) continue;
				let l = t.keyType._zod.run({
					value: n,
					issues: []
				}, i);
				if (l instanceof Promise) throw Error("Async schemas not supported in object keys currently");
				if (typeof n == "string" && zr.test(n) && l.issues.length) {
					let e = t.keyType._zod.run({
						value: Number(n),
						issues: []
					}, i);
					if (e instanceof Promise) throw Error("Async schemas not supported in object keys currently");
					e.issues.length === 0 && (l = e);
				}
				if (l.issues.length) {
					t.mode === "loose" ? r.value[n] = a[n] : s ? (c ??= [], c.push(n)) : r.issues.push({
						code: "invalid_key",
						origin: "record",
						issues: l.issues.map((e) => I(e, i, H())),
						input: n,
						path: [n],
						inst: e
					});
					continue;
				}
				let u = l.value;
				if (u === "__proto__") continue;
				let d = t.valueType._zod.run({
					value: a[n],
					issues: []
				}, i);
				d instanceof Promise ? o.push(d.then((e) => {
					e.issues.length && r.issues.push(...dn(n, e.issues)), r.value[u] = e.value;
				})) : (d.issues.length && r.issues.push(...dn(n, d.issues)), r.value[u] = d.value);
			}
			c && c.length > 0 && r.issues.push({
				code: "unrecognized_keys",
				input: a,
				inst: e,
				keys: c,
				continue: !0
			});
		}
		return o.length ? Promise.all(o).then(() => r) : r;
	};
}), ua = /*@__PURE__*/ z("$ZodEnum", (e, t) => {
	W.init(e, t);
	let n = kt(t.entries), r = new Set(n);
	e._zod.values = r, R(e, "pattern", (e) => {
		let t = kt(e.def.entries).filter((e) => Jt.has(typeof e));
		return RegExp(t.length ? `^(${t.map((e) => Yt(e.toString())).join("|")})$` : "^[^\\s\\S]$");
	}), e._zod.parse = (t, i) => {
		let a = t.value;
		return r.has(a) || t.issues.push({
			code: "invalid_value",
			values: n,
			input: a,
			inst: e
		}), t;
	};
}), da = /*@__PURE__*/ z("$ZodLiteral", (e, t) => {
	W.init(e, t);
	let n = new Set(t.values);
	e._zod.values = n, R(e, "pattern", (e) => {
		let t = e.def.values;
		return RegExp(t.length ? `^(${t.map((e) => typeof e == "string" ? Yt(e) : e ? Yt(e.toString()) : String(e)).join("|")})$` : "^[^\\s\\S]$");
	}), e._zod.parse = (r, i) => {
		let a = r.value;
		return n.has(a) || r.issues.push({
			code: "invalid_value",
			values: t.values,
			input: a,
			inst: e
		}), r;
	};
}), fa = /*@__PURE__*/ z("$ZodTransform", (e, t) => {
	W.init(e, t), e._zod.optin = "optional", V.memoizer?.guard(e), e._zod.parse = (n, r) => {
		if (r.direction === "backward") throw new Fn(e.constructor.name);
		let i = t.transform(n.value, n);
		if (r.async) return (i instanceof Promise ? i : Promise.resolve(i)).then((e) => (n.value = e, n));
		if (i instanceof Promise) throw new B();
		return n.value = i, n;
	};
});
function pa(e, t) {
	return e.value = t.issues.length ? void 0 : t.value, e;
}
var ma = /*@__PURE__*/ z("$ZodOptional", (e, t) => {
	W.init(e, t), R(e, "optin", (e) => e.def.innerType._zod.optin === "defaulted" ? "defaulted" : "optional"), e._zod.optout = "optional", R(e, "values", (e) => {
		let t = e.def.innerType._zod.values;
		return t ? /* @__PURE__ */ new Set([...t, void 0]) : void 0;
	}), R(e, "pattern", (e) => {
		let t = e.def.innerType._zod.pattern;
		return t ? RegExp(`^(${Ft(t.source)})?$`) : void 0;
	}), e._zod.parse = (e, n) => {
		if (e.value === void 0) {
			if (t.innerType._zod.optin !== "defaulted") return e;
			let r = t.innerType._zod.run({
				value: e.value,
				issues: []
			}, n);
			return r instanceof Promise ? r.then((t) => pa(e, t)) : pa(e, r);
		}
		return t.innerType._zod.run(e, n);
	};
}), ha = /*@__PURE__*/ z("$ZodExactOptional", (e, t) => {
	ma.init(e, t), R(e, "values", (e) => e.def.innerType._zod.values), R(e, "pattern", (e) => e.def.innerType._zod.pattern), e._zod.parse = (e, n) => t.innerType._zod.run(e, n);
}), ga = /*@__PURE__*/ z("$ZodNullable", (e, t) => {
	W.init(e, t), R(e, "optin", (e) => e.def.innerType._zod.optin), R(e, "optout", (e) => e.def.innerType._zod.optout), R(e, "pattern", (e) => {
		let t = e.def.innerType._zod.pattern;
		return t ? RegExp(`^(${Ft(t.source)}|null)$`) : void 0;
	}), R(e, "values", (e) => e.def.innerType._zod.values ? /* @__PURE__ */ new Set([...e.def.innerType._zod.values, null]) : void 0), e._zod.parse = (e, n) => e.value === null ? e : t.innerType._zod.run(e, n);
}), _a = /*@__PURE__*/ z("$ZodDefault", (e, t) => {
	W.init(e, t), e._zod.optin = "defaulted", R(e, "values", (e) => e.def.innerType._zod.values), e._zod.parse = (e, n) => {
		if (n.direction === "backward") return t.innerType._zod.run(e, n);
		if (e.value === void 0) return e.value = t.defaultValue, e;
		let r = t.innerType._zod.run(e, n);
		return r instanceof Promise ? r.then((e) => va(e, t)) : va(r, t);
	};
});
function va(e, t) {
	return e.value === void 0 && (e.value = t.defaultValue), e;
}
var ya = /*@__PURE__*/ z("$ZodPrefault", (e, t) => {
	W.init(e, t), e._zod.optin = "defaulted", R(e, "values", (e) => e.def.innerType._zod.values), e._zod.parse = (e, n) => (n.direction === "backward" || e.value === void 0 && (e.value = t.defaultValue), t.innerType._zod.run(e, n));
}), ba = /*@__PURE__*/ z("$ZodNonOptional", (e, t) => {
	W.init(e, t), R(e, "values", (e) => {
		let t = e.def.innerType._zod.values;
		return t ? new Set([...t].filter((e) => e !== void 0)) : void 0;
	}), e._zod.parse = (n, r) => {
		let i = t.innerType._zod.run(n, r);
		return i instanceof Promise ? i.then((t) => xa(t, e)) : xa(i, e);
	};
});
function xa(e, t) {
	return !e.issues.length && e.value === void 0 && e.issues.push({
		code: "invalid_type",
		expected: "nonoptional",
		input: e.value,
		inst: t
	}), e;
}
function Sa(e, t, n, r) {
	return t.issues.length ? (e.value = n.catchValue({
		...t,
		value: e.value,
		error: { issues: t.issues.map((e) => I(e, r, H())) },
		input: e.value
	}), e) : (e.value = t.value, t.memo && (e.memo = !0), e);
}
var Ca = /*@__PURE__*/ z("$ZodCatch", (e, t) => {
	W.init(e, t), R(e, "optin", (e) => e.def.innerType._zod.optin === "defaulted" ? "defaulted" : "optional"), R(e, "optout", (e) => e.def.innerType._zod.optout), R(e, "values", (e) => e.def.innerType._zod.values), e._zod.parse = (e, n) => {
		if (n.direction === "backward") return t.innerType._zod.run(e, n);
		let r = t.innerType._zod.run({
			value: e.value,
			issues: []
		}, n);
		return r instanceof Promise ? r.then((r) => Sa(e, r, t, n)) : Sa(e, r, t, n);
	};
}), wa = /*@__PURE__*/ z("$ZodPipe", (e, t) => {
	W.init(e, t), R(e, "values", (e) => e.def.in._zod.values), R(e, "optin", (e) => e.def.in._zod.optin), R(e, "optout", (e) => e.def.out._zod.optout), R(e, "propValues", (e) => e.def.in._zod.propValues), e._zod.parse = (e, n) => {
		if (n.direction === "backward") {
			let r = t.out._zod.run(e, n);
			return r instanceof Promise ? r.then((e) => Ta(e, t.in, n)) : Ta(r, t.in, n);
		}
		let r = t.in._zod.run(e, n);
		return r instanceof Promise ? r.then((e) => Ta(e, t.out, n)) : Ta(r, t.out, n);
	};
});
function Ta(e, t, n) {
	return e.issues.some((e) => e.code !== "unrecognized_keys") ? (e.aborted = !0, e) : t._zod.run({
		value: e.value,
		issues: e.issues
	}, n);
}
var Ea = /*@__PURE__*/ z("$ZodReadonly", (e, t) => {
	W.init(e, t), R(e, "propValues", (e) => e.def.innerType._zod.propValues), R(e, "values", (e) => e.def.innerType._zod.values), R(e, "optin", (e) => e.def.innerType?._zod?.optin), R(e, "optout", (e) => e.def.innerType?._zod?.optout), e._zod.parse = (e, n) => {
		if (n.direction === "backward") return t.innerType._zod.run(e, n);
		let r = t.innerType._zod.run(e, n);
		return r instanceof Promise ? r.then(Da) : Da(r);
	};
});
function Da(e) {
	return e.memo || (e.value = Object.freeze(e.value)), e;
}
var Oa = /*@__PURE__*/ z("$ZodCustom", (e, t) => {
	U.init(e, t), W.init(e, t), e._zod.parse = (e, t) => e, e._zod.check = (n) => {
		let r = n.value, i = t.fn(r);
		if (i instanceof Promise) return i.then((t) => ka(t, n, r, e));
		ka(i, n, r, e);
	};
});
function ka(e, t, n, r) {
	if (!e) {
		let e = {
			code: "custom",
			input: n,
			inst: r,
			path: [...r._zod.def.path ?? []],
			continue: !r._zod.def.abort
		};
		r._zod.def.params && (e.params = r._zod.def.params), t.issues.push(yn(e));
	}
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/memoizer.js
var Aa = class extends Error {
	constructor() {
		super("Cannot parse a reference cycle that closes through a transform"), this.name = "ZodCyclicError";
	}
}, ja = "~memo", Ma = [];
function Na(e) {
	return typeof e == "object" && !!e;
}
function Pa(e) {
	return e.map((e) => e.path ? {
		...e,
		path: e.path.slice()
	} : { ...e });
}
var Fa = /*@__PURE__*/ new WeakMap(), Ia = 0, La = 1, Ra = 2;
function za(e, t, n) {
	let r = Fa.get(e);
	if (r !== void 0) return r ? Ra : Ia;
	if (t.has(e)) return Ra;
	t.add(e);
	let i = Ia, a = (e) => {
		if (i !== Ra && e?._zod) {
			let r = za(e, t, n);
			r > i && (i = r);
		}
	}, o = (e, r) => {
		let i = Ia;
		for (let a of Reflect.ownKeys(e)) {
			let o = Object.getOwnPropertyDescriptor(e, a);
			if (r && !o.enumerable) continue;
			let s = o.get ? La : o.value?._zod ? za(o.value, t, n) : Ia;
			s > i && (i = s);
		}
		return i;
	}, s = (e) => {
		e > i && (i = e);
	}, c = e._zod.def;
	switch (c.type) {
		case "object": {
			let e = It(c);
			s(e ? o(e, !0) : La), a(c.catchall);
			break;
		}
		case "array":
			a(c.element);
			break;
		case "tuple":
			for (let e of c.items) a(e);
			a(c.rest);
			break;
		case "record":
		case "map":
			a(c.keyType), a(c.valueType);
			break;
		case "set":
			a(c.valueType);
			break;
		case "union":
			for (let e of c.options) a(e);
			break;
		case "intersection":
			a(c.left), a(c.right);
			break;
		case "optional":
		case "nullable":
		case "default":
		case "prefault":
		case "catch":
		case "readonly":
		case "nonoptional":
		case "promise":
		case "success":
			a(c.innerType);
			break;
		case "pipe":
			a(c.in), a(c.out);
			break;
		case "function":
			a(c.input), a(c.output);
			break;
		case "lazy": {
			let r = c._cachedInner ?? (n ? e._zod.innerType : void 0);
			s(r ? za(r, t, !1) : La);
			break;
		}
		case "template_literal":
		case "string":
		case "number":
		case "int":
		case "boolean":
		case "bigint":
		case "symbol":
		case "undefined":
		case "null":
		case "void":
		case "never":
		case "any":
		case "unknown":
		case "date":
		case "nan":
		case "enum":
		case "literal":
		case "file":
		case "transform":
		case "custom": break;
		default: for (let e in c) {
			let t = Object.getOwnPropertyDescriptor(c, e);
			if (!t || t.get) continue;
			let n = t.value;
			if (n && typeof n == "object") {
				if (n._zod) a(n);
				else if (Array.isArray(n)) for (let e of n) a(e);
			}
		}
	}
	return t.delete(e), Ba(e, i);
}
function Ba(e, t) {
	return t !== La && Fa.set(e, t === Ra), t;
}
function Va(e, t) {
	let n = e.buckets.get(t);
	return n || (n = /* @__PURE__ */ new WeakMap(), e.buckets.set(t, n)), n;
}
var Ha, Ua = [], Wa = {
	alloc(e, t, n) {
		let r = Ha;
		if (!r) return n;
		Ha = void 0;
		let i = {
			value: n,
			issues: null
		};
		return r.set(t.value, i), Ua.push(i), n;
	},
	guard(e) {
		var t;
		(t = e._zod).deferred ?? (t.deferred = []), e._zod.deferred.push(() => {
			let t = e._zod.parse, n = (e, n) => {
				if (n.direction !== "backward" && Ka(n, e.value)) throw new Aa();
				return t(e, n);
			};
			e._zod.parse = n, e._zod.run === t && (e._zod.run = n);
		});
	},
	attach(e) {
		var t;
		let n, r = !1, i, a;
		(t = e._zod).deferred ?? (t.deferred = []), e._zod.deferred.push(() => {
			let t = e._zod.parse, o = (s, c) => {
				if (n === void 0) {
					let i = za(e, /* @__PURE__ */ new Set(), !1);
					if (i === Ia) return e._zod.parse = t, e._zod.run === o && (e._zod.run = t), t(s, c);
					i === Ra || r ? n = !0 : r = !0;
				}
				let l = s.value;
				if (!Na(l)) return t(s, c);
				let u = c[ja];
				u || (u = {
					buckets: /* @__PURE__ */ new WeakMap(),
					backEdges: void 0
				}, c[ja] = u);
				let d;
				i === c ? d = a : (d = Va(u, e), i = c, a = d);
				let f = d.get(l);
				if (f) return s.value = f.value, f.issues ? f.issues.length && s.issues.push(...Pa(f.issues)) : (s.memo = !0, u.backEdges ?? (u.backEdges = /* @__PURE__ */ new WeakSet()), u.backEdges.add(f.value)), s;
				Ha = d;
				let p = Ua.length, m = t(s, c);
				Ha = void 0;
				let h = Ua.length > p ? Ua.pop() : void 0;
				return m instanceof Promise ? m.then((e) => (h && (h.issues = e.issues.length ? Pa(e.issues) : Ma), e)) : (h && (h.issues = m.issues.length ? Pa(m.issues) : Ma), m);
			};
			e._zod.parse = o, e._zod.run === t && (e._zod.run = o);
		});
	}
};
function Ga() {
	return Wa;
}
function Ka(e, t) {
	let n = e[ja]?.backEdges;
	return n !== void 0 && Na(t) && n.has(t);
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/locales/en.js
var qa = () => {
	let e = {
		string: {
			unit: "characters",
			verb: "to have"
		},
		file: {
			unit: "bytes",
			verb: "to have"
		},
		array: {
			unit: "items",
			verb: "to have"
		},
		set: {
			unit: "items",
			verb: "to have"
		},
		map: {
			unit: "entries",
			verb: "to have"
		}
	};
	function t(t) {
		return e[t] ?? null;
	}
	let n = {
		regex: "input",
		email: "email address",
		url: "URL",
		emoji: "emoji",
		uuid: "UUID",
		uuidv4: "UUIDv4",
		uuidv6: "UUIDv6",
		nanoid: "nanoid",
		guid: "GUID",
		cuid: "cuid",
		cuid2: "cuid2",
		ulid: "ULID",
		xid: "XID",
		ksuid: "KSUID",
		datetime: "ISO datetime",
		date: "ISO date",
		time: "ISO time",
		duration: "ISO duration",
		ipv4: "IPv4 address",
		ipv6: "IPv6 address",
		mac: "MAC address",
		cidrv4: "IPv4 range",
		cidrv6: "IPv6 range",
		base64: "base64-encoded string",
		base64url: "base64url-encoded string",
		json_string: "JSON string",
		e164: "E.164 number",
		currency_code: "currency code",
		credit_card: "credit card number",
		iban: "IBAN",
		jwt: "JWT",
		template_literal: "input"
	}, r = { nan: "NaN" };
	function i(e, t) {
		return e === "number" && typeof t == "number" && !Number.isFinite(t) ? String(t) : r[e] ?? e;
	}
	return (e) => {
		switch (e.code) {
			case "invalid_type": return `Invalid input: expected ${i(e.expected)}, received ${i(vn(e.input), e.input)}`;
			case "invalid_value": return e.values.length === 1 ? `Invalid input: expected ${Xt(e.values[0])}` : `Invalid option: expected one of ${At(e.values, "|")}`;
			case "too_big": {
				let n = e.exact ? "exactly " : e.inclusive ? "<=" : "<", r = t(e.origin);
				return r ? `Too big: expected ${e.origin ?? "value"} to have ${n}${e.maximum.toString()} ${r.unit ?? "elements"}` : `Too big: expected ${e.origin ?? "value"} to be ${n}${e.maximum.toString()}`;
			}
			case "too_small": {
				let n = e.exact ? "exactly " : e.inclusive ? ">=" : ">", r = t(e.origin);
				return r ? `Too small: expected ${e.origin} to have ${n}${e.minimum.toString()} ${r.unit}` : `Too small: expected ${e.origin} to be ${n}${e.minimum.toString()}`;
			}
			case "invalid_format": {
				let t = e;
				return t.format === "starts_with" ? `Invalid string: must start with "${t.prefix}"` : t.format === "ends_with" ? `Invalid string: must end with "${t.suffix}"` : t.format === "includes" ? `Invalid string: must include "${t.includes}"` : t.format === "regex" ? `Invalid string: must match pattern ${t.pattern}` : `Invalid ${n[t.format] ?? e.format}`;
			}
			case "not_multiple_of": return `Invalid number: must be a multiple of ${e.divisor}`;
			case "unrecognized_keys": return `Unrecognized key${e.keys.length > 1 ? "s" : ""}: ${At(e.keys, ", ")}`;
			case "invalid_key": return `Invalid key in ${e.origin}`;
			case "invalid_union": return e.options && Array.isArray(e.options) && e.options.length > 0 ? `Invalid discriminator value. Expected ${e.options.map((e) => `'${e}'`).join(" | ")}` : e.inclusive === !1 ? "Invalid input: more than one option matched" : "Invalid input";
			case "invalid_element": return `Invalid value in ${e.origin}`;
			default: return "Invalid input";
		}
	};
};
function Ja() {
	return { localeError: qa() };
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/registries.js
var Ya, Xa = class {
	constructor() {
		this._map = /* @__PURE__ */ new WeakMap(), this._idmap = /* @__PURE__ */ new Map();
	}
	add(e, ...t) {
		let n = t[0];
		return this._map.set(e, n), n && typeof n == "object" && "id" in n && this._idmap.set(n.id, e), this;
	}
	clear() {
		return this._map = /* @__PURE__ */ new WeakMap(), this._idmap = /* @__PURE__ */ new Map(), this;
	}
	remove(e) {
		let t = this._map.get(e);
		return t && typeof t == "object" && "id" in t && this._idmap.delete(t.id), this._map.delete(e), this;
	}
	get(e) {
		let t = e._zod.parent;
		if (t) {
			let n = { ...this.get(t) ?? {} };
			delete n.id;
			let r = {
				...n,
				...this._map.get(e)
			};
			return Object.keys(r).length ? r : void 0;
		}
		return this._map.get(e);
	}
	has(e) {
		return this._map.has(e);
	}
};
function Za() {
	return new Xa();
}
(Ya = globalThis).__zod_globalRegistry ?? (Ya.__zod_globalRegistry = Za());
var Qa = globalThis.__zod_globalRegistry;
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/api.js
function $a(e) {
	return e.checks &&= [...e.checks], e;
}
// @__NO_SIDE_EFFECTS__
function eo(e, t) {
	return new e($a({
		type: "string",
		...P(t)
	}));
}
// @__NO_SIDE_EFFECTS__
function to(e, t) {
	return new e({
		type: "string",
		format: "email",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function no(e, t) {
	return new e({
		type: "string",
		format: "guid",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ro(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function io(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		version: "v4",
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ao(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		version: "v6",
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function oo(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		version: "v7",
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function so(e, t) {
	return new e({
		type: "string",
		format: "url",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function co(e, t) {
	return new e({
		type: "string",
		format: "emoji",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function lo(e, t) {
	return new e({
		type: "string",
		format: "nanoid",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function uo(e, t) {
	return new e({
		type: "string",
		format: "cuid",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function fo(e, t) {
	return new e({
		type: "string",
		format: "cuid2",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function po(e, t) {
	return new e({
		type: "string",
		format: "ulid",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function mo(e, t) {
	return new e({
		type: "string",
		format: "xid",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ho(e, t) {
	return new e({
		type: "string",
		format: "ksuid",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function go(e, t) {
	return new e({
		type: "string",
		format: "ipv4",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function _o(e, t) {
	return new e({
		type: "string",
		format: "ipv6",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function vo(e, t) {
	return new e({
		type: "string",
		format: "cidrv4",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function yo(e, t) {
	return new e({
		type: "string",
		format: "cidrv6",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function bo(e, t) {
	return new e({
		type: "string",
		format: "base64",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function xo(e, t) {
	return new e({
		type: "string",
		format: "base64url",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function So(e, t) {
	return new e({
		type: "string",
		format: "e164",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Co(e, t) {
	return new e({
		type: "string",
		format: "jwt",
		check: "string_format",
		abort: !1,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function wo(e, t) {
	return new e({
		type: "string",
		format: "datetime",
		check: "string_format",
		offset: !1,
		local: !1,
		precision: null,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function To(e, t) {
	return new e({
		type: "string",
		format: "date",
		check: "string_format",
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Eo(e, t) {
	return new e({
		type: "string",
		format: "time",
		check: "string_format",
		precision: null,
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Do(e, t) {
	return new e({
		type: "string",
		format: "duration",
		check: "string_format",
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Oo(e, t) {
	return new e({
		type: "boolean",
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ko(e) {
	return new e({ type: "unknown" });
}
// @__NO_SIDE_EFFECTS__
function Ao(e, t) {
	return new e({
		type: "never",
		...P(t)
	});
}
// @__NO_SIDE_EFFECTS__
function jo(e, t) {
	return new Wr({
		check: "max_length",
		...P(t),
		maximum: e
	});
}
// @__NO_SIDE_EFFECTS__
function Mo(e, t) {
	return new Gr({
		check: "min_length",
		...P(t),
		minimum: e
	});
}
// @__NO_SIDE_EFFECTS__
function No(e, t) {
	return new Kr({
		check: "length_equals",
		...P(t),
		length: e
	});
}
// @__NO_SIDE_EFFECTS__
function Po(e, t) {
	return new Jr({
		check: "string_format",
		format: "regex",
		...P(t),
		pattern: e
	});
}
// @__NO_SIDE_EFFECTS__
function Fo(e) {
	return new Yr({
		check: "string_format",
		format: "lowercase",
		...P(e)
	});
}
// @__NO_SIDE_EFFECTS__
function Io(e) {
	return new Xr({
		check: "string_format",
		format: "uppercase",
		...P(e)
	});
}
// @__NO_SIDE_EFFECTS__
function Lo(e, t) {
	return new Zr({
		check: "string_format",
		format: "includes",
		...P(t),
		includes: e
	});
}
// @__NO_SIDE_EFFECTS__
function Ro(e, t) {
	return new Qr({
		check: "string_format",
		format: "starts_with",
		...P(t),
		prefix: e
	});
}
// @__NO_SIDE_EFFECTS__
function zo(e, t) {
	return new $r({
		check: "string_format",
		format: "ends_with",
		...P(t),
		suffix: e
	});
}
// @__NO_SIDE_EFFECTS__
function Bo(e) {
	return new ei({
		check: "overwrite",
		tx: e
	});
}
// @__NO_SIDE_EFFECTS__
function Vo(e) {
	return /* @__PURE__ */ Bo((t) => t.normalize(e));
}
// @__NO_SIDE_EFFECTS__
function Ho() {
	return /* @__PURE__ */ Bo((e) => e.trim());
}
// @__NO_SIDE_EFFECTS__
function Uo() {
	return /* @__PURE__ */ Bo((e) => e.toLowerCase());
}
// @__NO_SIDE_EFFECTS__
function Wo() {
	return /* @__PURE__ */ Bo((e) => e.toUpperCase());
}
// @__NO_SIDE_EFFECTS__
function Go() {
	return /* @__PURE__ */ Bo((e) => Ht(e));
}
// @__NO_SIDE_EFFECTS__
function Ko(e, t, n) {
	return new e({
		type: "array",
		element: t,
		...P(n)
	});
}
// @__NO_SIDE_EFFECTS__
function qo(e, t, n) {
	return new e({
		type: "custom",
		check: "custom",
		fn: t,
		...P(n)
	});
}
// @__NO_SIDE_EFFECTS__
function Jo(e, t) {
	let n = /* @__PURE__ */ Yo((t) => (t.addIssue = (e) => {
		if (typeof e == "string") t.issues.push(yn(e, t.value, n._zod.def));
		else {
			let r = e;
			r.fatal && (r.continue = !1), r.code ??= "custom", "input" in r || (r.input = t.value), r.inst ??= n, r.continue ??= !n._zod.def.abort, t.issues.push(yn(r));
		}
	}, e(t.value, t)), t);
	return n;
}
// @__NO_SIDE_EFFECTS__
function Yo(e, t) {
	let n = new U({
		check: "custom",
		...P(t)
	});
	return n._zod.check = e, n;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/to-json-schema.js
function Xo(e, ...t) {
	for (let n of t) for (let t of Reflect.ownKeys(n)) Object.prototype.propertyIsEnumerable.call(n, t) && A(e, t, n[t]);
	return e;
}
function Zo(e) {
	let t = e?.target ?? "draft-2020-12";
	return t === "draft-4" && (t = "draft-04"), t === "draft-7" && (t = "draft-07"), {
		processors: e.processors ?? {},
		metadataRegistry: e?.metadata ?? Qa,
		target: t,
		unrepresentable: e?.unrepresentable ?? "throw",
		override: e?.override ?? (() => {}),
		io: e?.io ?? "output",
		counter: 0,
		seen: /* @__PURE__ */ new Map(),
		sharedDefsExtractedFor: void 0,
		sharedEmitDoneFor: void 0,
		cycles: e?.cycles ?? "ref",
		reused: e?.reused ?? "inline",
		intersections: [],
		deferred: [],
		external: e?.external ?? void 0
	};
}
function K(e, t, n, r, i) {
	let a = typeof t.unrepresentable == "function" ? t.unrepresentable({
		zodSchema: e,
		path: r.path,
		message: i
	}) : t.unrepresentable;
	if (a === "any") return !1;
	if (a === void 0 || a === "throw") throw Error(i);
	return Object.assign(n, a), !0;
}
function q(e, t, n = {
	path: [],
	schemaPath: []
}) {
	var r;
	let i = e._zod.def, a = t.seen.get(e);
	if (a) return a.count++, n.schemaPath.includes(e) && (a.cycle = n.path), a.schema;
	let o = {
		schema: {},
		count: 1,
		cycle: void 0,
		path: n.path
	};
	t.seen.set(e, o), t.sharedDefsExtractedFor = void 0, t.sharedEmitDoneFor = void 0;
	let s = e._zod.toJSONSchema?.();
	if (s) o.schema = s;
	else {
		let r = {
			...n,
			schemaPath: [...n.schemaPath, e],
			path: n.path
		};
		if (e._zod.processJSONSchema) e._zod.processJSONSchema(t, o.schema, r);
		else {
			let n = o.schema, a = t.processors[i.type];
			if (!a) throw Error(`[toJSONSchema]: Non-representable type encountered: ${i.type}`);
			a(e, t, n, r);
		}
		let a = e._zod.parent;
		a && (o.ref ||= a, q(a, t, r), t.seen.get(a).isParent = !0);
	}
	let c = t.metadataRegistry.get(e);
	return c && Xo(o.schema, c), t.io === "input" && J(e) && (delete o.schema.examples, delete o.schema.default), t.io === "input" && "_prefault" in o.schema && ((r = o.schema).default ?? (r.default = o.schema._prefault)), delete o.schema._prefault, t.seen.get(e).schema;
}
function Qo(e) {
	return e.replace(/~/g, "~0").replace(/\//g, "~1");
}
function $o(e, t) {
	let n = e.seen.get(t);
	if (!n) throw Error("Unprocessed schema. This is a bug in Zod.");
	if (e.external && e.sharedDefsExtractedFor === e.external) return;
	let r = /* @__PURE__ */ new Map();
	for (let t of e.seen.entries()) {
		let n = e.metadataRegistry.get(t[0])?.id;
		if (n) {
			let e = r.get(n);
			if (e && e !== t[0]) throw Error(`Duplicate schema id "${n}" detected during JSON Schema conversion. Two different schemas cannot share the same id when converted together.`);
			r.set(n, t[0]);
		}
	}
	let i = (t) => {
		let r = e.target === "draft-2020-12" ? "$defs" : "definitions";
		if (e.external) {
			let n = e.external.registry.get(t[0])?.id, i = e.external.uri ?? ((e) => e);
			if (n) return { ref: i(n) };
			let a = t[1].defId ?? t[1].schema.id ?? `schema${e.counter++}`;
			return t[1].defId = a, {
				defId: a,
				ref: `${i("__shared")}#/${r}/${Qo(a)}`
			};
		}
		let i = `#/${r}/`;
		if (t[1] === n && !t[1].schema.id) return { ref: "#" };
		let a = t[1].schema.id ?? `__schema${e.counter++}`;
		return {
			defId: a,
			ref: i + Qo(a)
		};
	}, a = (e) => {
		if (e[1].schema.$ref) return;
		let t = e[1], { ref: n, defId: r } = i(e);
		t.def = { ...t.schema }, r && (t.defId = r);
		let a = t.schema;
		for (let e in a) delete a[e];
		a.$ref = n;
	};
	if (e.cycles === "throw") for (let t of e.seen.entries()) {
		let e = t[1];
		if (e.cycle) throw Error(`Cycle detected: #/${e.cycle?.join("/")}/<root>

Set the \`cycles\` parameter to \`"ref"\` to resolve cyclical schemas with defs.`);
	}
	for (let n of e.seen.entries()) {
		let r = n[1];
		if (t === n[0]) a(n);
		else {
			if (e.external) {
				let r = e.external.registry.get(n[0])?.id;
				if (t !== n[0] && r) {
					a(n);
					continue;
				}
			}
			(e.metadataRegistry.get(n[0])?.id || r.cycle || r.count > 1 && e.reused === "ref") && a(n);
		}
	}
	e.external && (e.sharedDefsExtractedFor = e.external);
}
function es(e) {
	let t = e.anyOf;
	if (!Array.isArray(t) || t.length === 0 || e.type !== void 0) return;
	let n = [];
	for (let e of t) {
		if (!e || typeof e != "object") return;
		es(e);
		let t = Object.keys(e);
		if (t.length !== 1 || t[0] !== "type") return;
		let r = e.type;
		for (let e of Array.isArray(r) ? r : [r]) {
			if (typeof e != "string") return;
			n.includes(e) || n.push(e);
		}
	}
	delete e.anyOf, e.type = n.length === 1 ? n[0] : n;
}
var ts = /* @__PURE__ */ new Set([
	"type",
	"properties",
	"required",
	"additionalProperties"
]), ns = ["oneOf", "anyOf"];
function rs(e) {
	let t = e.additionalProperties;
	return t === void 0 || t === !1 || typeof t != "object" || !t ? null : Object.keys(t).length ? t : null;
}
function is(e) {
	let t = [];
	for (let n of e) {
		if (typeof n != "object" || n.type !== "object") return null;
		for (let e in n) if (!ts.has(e)) return null;
		t.push(n);
	}
	let n = {}, r = /* @__PURE__ */ new Set();
	for (let e of t) {
		for (let r in e.properties) {
			if (Object.prototype.hasOwnProperty.call(n, r)) continue;
			let e = [];
			for (let n of t) {
				let t = n.properties?.[r] ?? rs(n);
				t != null && (e.some((e) => JSON.stringify(e) === JSON.stringify(t)) || e.push(t));
			}
			A(n, r, e.length === 1 ? e[0] : is(e) ?? { allOf: e });
		}
		for (let t of e.required ?? []) r.add(t);
	}
	let i = {
		type: "object",
		properties: n
	};
	if (r.size && (i.required = [...r]), t.every((e) => e.additionalProperties === !1)) i.additionalProperties = !1;
	else {
		let e = [];
		for (let n of t) {
			let t = rs(n);
			t && !e.some((e) => JSON.stringify(e) === JSON.stringify(t)) && e.push(t);
		}
		e.length === 1 ? i.additionalProperties = e[0] : e.length > 1 && (i.additionalProperties = { allOf: e });
	}
	return i;
}
function as(e) {
	let t = e.allOf;
	if (!Array.isArray(t) || t.length < 2) return;
	for (let t of ts) if (t in e) return;
	let n = t.filter((e) => ns.some((t) => Array.isArray(e[t]))), r = null;
	if (!n.length) r = is(t);
	else {
		let e = n[0], i = ns.find((t) => Array.isArray(e[t]));
		if (Object.keys(e).length !== 1) return;
		let a = t.filter((t) => t !== e), o = e[i].map((e) => is([...a, e]));
		if (o.some((e) => !e)) return;
		r = { [i]: o };
	}
	r && (delete e.allOf, Xo(e, r));
}
function os(e, t) {
	let n = e.seen.get(t);
	if (!n) throw Error("Unprocessed schema. This is a bug in Zod.");
	let r = (t) => {
		let n = e.seen.get(t);
		if (n.ref === null) return;
		let i = n.def ?? n.schema, a = { ...i }, o = n.ref;
		if (n.ref = null, o) {
			r(o);
			let n = e.seen.get(o), s = n.schema;
			if (s.$ref && (e.target === "draft-07" || e.target === "draft-04" || e.target === "openapi-3.0") ? (i.allOf = i.allOf ?? [], i.allOf.push(s)) : Xo(i, s), Xo(i, a), t._zod.parent === o) for (let e in i) e !== "$ref" && e !== "allOf" && (e in a || delete i[e]);
			if (s.$ref && n.def) for (let e in i) e !== "$ref" && e !== "allOf" && e in n.def && JSON.stringify(i[e]) === JSON.stringify(n.def[e]) && delete i[e];
		}
		let s = t._zod.parent;
		if (s && s !== o) {
			r(s);
			let t = e.seen.get(s);
			if (t?.schema.$ref && (i.$ref = t.schema.$ref, t.def)) for (let e in i) e !== "$ref" && e !== "allOf" && e in t.def && JSON.stringify(i[e]) === JSON.stringify(t.def[e]) && delete i[e];
		}
		e.override({
			zodSchema: t,
			jsonSchema: i,
			path: n.path ?? []
		});
	};
	if (!e.external || e.sharedEmitDoneFor !== e.external) {
		for (let t of [...e.seen.entries()].reverse()) r(t[0]);
		if (e.target !== "openapi-3.0") for (let t of e.seen.entries()) es(t[1].def ?? t[1].schema);
		for (let t of e.deferred) t();
		if (e.intersections.length) {
			let t = /* @__PURE__ */ new Map();
			for (let n of e.seen.values()) for (let e of [n.schema, n.def]) {
				let n = e?.allOf;
				if (!Array.isArray(n)) continue;
				let r = t.get(n);
				r ? r.push(e) : t.set(n, [e]);
			}
			for (let n of e.intersections) for (let e of t.get(n) ?? []) as(e);
		}
	}
	let i = {};
	if (e.target === "draft-2020-12" ? i.$schema = "https://json-schema.org/draft/2020-12/schema" : e.target === "draft-07" ? i.$schema = "http://json-schema.org/draft-07/schema#" : e.target === "draft-04" ? i.$schema = "http://json-schema.org/draft-04/schema#" : e.target, e.external?.uri) {
		let n = e.external.registry.get(t)?.id;
		if (!n) throw Error("Schema is missing an `id` property");
		i.$id = e.external.uri(n);
	}
	Xo(i, n.defId ? n.schema : n.def ?? n.schema);
	let a = e.metadataRegistry.get(t)?.id;
	a !== void 0 && i.id === a && delete i.id;
	let o = e.external?.defs ?? {};
	if (!e.external || e.sharedEmitDoneFor !== e.external) for (let t of e.seen.entries()) {
		let e = t[1];
		e.def && e.defId && (e.def.id === e.defId && delete e.def.id, A(o, e.defId, e.def));
	}
	e.external && (e.sharedEmitDoneFor = e.external), e.external || Object.keys(o).length > 0 && (e.target === "draft-2020-12" ? i.$defs = o : i.definitions = o);
	try {
		let n = JSON.parse(JSON.stringify(i));
		return Object.defineProperty(n, "~standard", {
			value: {
				...t["~standard"],
				jsonSchema: {
					input: cs(t, "input", e.processors),
					output: cs(t, "output", e.processors)
				}
			},
			enumerable: !1,
			writable: !1
		}), n;
	} catch {
		throw Error("Error converting schema to JSON.");
	}
}
function J(e, t) {
	let n = t ?? { seen: /* @__PURE__ */ new Set() };
	if (n.seen.has(e)) return !1;
	n.seen.add(e);
	let r = e._zod.def;
	if (r.type === "transform") return !0;
	if (r.type === "array") return J(r.element, n);
	if (r.type === "set") return J(r.valueType, n);
	if (r.type === "lazy") return J(r.getter(), n);
	if (r.type === "promise" || r.type === "optional" || r.type === "nonoptional" || r.type === "nullable" || r.type === "readonly" || r.type === "default" || r.type === "prefault" || r.type === "catch") return J(r.innerType, n);
	if (r.type === "intersection") return J(r.left, n) || J(r.right, n);
	if (r.type === "record" || r.type === "map") return J(r.keyType, n) || J(r.valueType, n);
	if (r.type === "pipe") return e._zod.traits.has("$ZodCodec") ? !0 : J(r.in, n) || J(r.out, n);
	if (r.type === "object") {
		for (let e in r.shape) if (J(r.shape[e], n)) return !0;
		return !1;
	}
	if (r.type === "union") {
		for (let e of r.options) if (J(e, n)) return !0;
		return !1;
	}
	if (r.type === "tuple") {
		for (let e of r.items) if (J(e, n)) return !0;
		return !!(r.rest && J(r.rest, n));
	}
	return !1;
}
var ss = (e, t = {}) => (n) => {
	let r = Zo({
		...n,
		processors: t
	});
	return q(e, r), $o(r, e), os(r, e);
}, cs = (e, t, n = {}) => (r) => {
	let { libraryOptions: i, target: a } = r ?? {}, o = Zo({
		...i ?? {},
		target: a,
		io: t,
		processors: n
	});
	return q(e, o), $o(o, e), os(o, e);
}, ls = (e, t, n) => {
	(e[t] === void 0 || n > e[t]) && (e[t] = n);
}, us = (e, t, n) => {
	(e[t] === void 0 || n < e[t]) && (e[t] = n);
}, ds = (e, t) => {
	ls(e, "minimum", t), us(e, "maximum", t);
}, fs = (e, t) => {
	e.multipleOf ??= [], e.multipleOf.includes(t) || e.multipleOf.push(t);
}, ps = (e, t) => {
	e.patterns ??= /* @__PURE__ */ new Set(), e.patterns.add(t);
}, ms = (e, t) => {
	e.mime = e.mime ? e.mime.filter((e) => t.includes(e)) : [...t];
}, hs = (e, t) => {
	e.format = t, t.includes("int") && (e.isInt = !0);
}, gs = (e, t) => ls(e, "minimum", t.minimum), _s = (e, t) => us(e, "maximum", t.maximum), vs = (e) => (t, n) => {
	hs(t, n.format);
	let [r, i] = e[n.format];
	ls(t, "minimum", r), us(t, "maximum", i);
}, ys = {
	greater_than: (e, t) => ls(e, t.inclusive ? "minimum" : "exclusiveMinimum", t.value),
	less_than: (e, t) => us(e, t.inclusive ? "maximum" : "exclusiveMaximum", t.value),
	multiple_of: (e, t) => fs(e, t.value),
	number_format: vs(Qt),
	bigint_format: vs($t),
	min_length: gs,
	max_length: _s,
	length_equals: (e, t) => ds(e, t.length),
	min_size: gs,
	max_size: _s,
	size_equals: (e, t) => ds(e, t.size),
	string_format: (e, t) => {
		hs(e, t.format), t.pattern && ps(e, t.pattern), (t.format === "base64" || t.format === "base64url") && (e.contentEncoding = t.format), (t.local || t.precision === -1) && (e.laxFormat = !0);
	},
	mime_type: (e, t) => ms(e, t.mime)
};
function bs(e) {
	let t = {}, n = e._zod.def, r = e._zod.traits.has("$ZodCheck") ? [e, ...n.checks ?? []] : n.checks ?? [];
	for (let e of r) ys[e._zod.def.check]?.(t, e._zod.def);
	let i = e._zod.bag;
	i.minimum !== void 0 && ls(t, "minimum", i.minimum), i.exclusiveMinimum !== void 0 && ls(t, "exclusiveMinimum", i.exclusiveMinimum), i.maximum !== void 0 && us(t, "maximum", i.maximum), i.exclusiveMaximum !== void 0 && us(t, "exclusiveMaximum", i.exclusiveMaximum), i.multipleOf !== void 0 && fs(t, i.multipleOf), i.format !== void 0 && (t.format ??= i.format, i.format.includes("int") && (t.isInt = !0)), i.mime && ms(t, i.mime);
	for (let e of i.patterns ?? []) ps(t, e);
	return t;
}
var xs = {
	guid: "uuid",
	url: "uri",
	datetime: "date-time",
	json_string: "json-string",
	regex: ""
}, Ss = /* @__PURE__ */ new Map([[Li, Dr], [zi, Or]]), Cs = (e) => Ss.get(e) ?? e, ws = (e, t, n, r) => {
	let i = n;
	i.type = "string";
	let { minimum: a, maximum: o, format: s, patterns: c, contentEncoding: l, laxFormat: u } = bs(e);
	if (typeof a == "number" && (i.minLength = a), typeof o == "number" && (i.maxLength = o), s && (i.format = xs[s] ?? s, i.format === "" && delete i.format, (s === "time" || u) && delete i.format), l && (i.contentEncoding = l), c && c.size > 0) {
		let e = [...c].map(Cs);
		e.length === 1 ? i.pattern = e[0].source : e.length > 1 && (i.allOf = [...e.map((e) => ({
			...t.target === "draft-07" || t.target === "draft-04" || t.target === "openapi-3.0" ? { type: "string" } : {},
			pattern: e.source
		}))]);
	}
}, Ts = (e, t, n, r) => {
	n.type = "boolean";
}, Es = (e, t, n, r) => {
	n.not = {};
}, Ds = (e, t, n, r) => {
	let i = kt(e._zod.def.entries);
	i.length === 0 ? n.not = {} : (i.every((e) => typeof e == "number") && (n.type = "number"), i.every((e) => typeof e == "string") && (n.type = "string"), n.enum = i);
}, Os = (e, t, n, r) => {
	let i = e._zod.def;
	if (i.values.length === 0) {
		n.not = {};
		return;
	}
	let a = [];
	for (let o of i.values) if (o === void 0) {
		if (K(e, t, n, r, "Literal `undefined` cannot be represented in JSON Schema")) return;
	} else if (typeof o == "bigint") {
		if (K(e, t, n, r, "BigInt literals cannot be represented in JSON Schema")) return;
		a.push(Number(o));
	} else a.push(o);
	if (a.length !== 0) {
		if (a.length === 1) {
			let e = a[0];
			n.type = e === null ? "null" : typeof e, t.target === "draft-04" || t.target === "openapi-3.0" ? n.enum = [e] : n.const = e;
		} else a.every((e) => typeof e == "number") && (n.type = "number"), a.every((e) => typeof e == "string") && (n.type = "string"), a.every((e) => typeof e == "boolean") && (n.type = "boolean"), a.every((e) => e === null) && (n.type = "null"), n.enum = a;
	}
}, ks = (e, t, n, r) => {
	K(e, t, n, r, "Custom types cannot be represented in JSON Schema");
}, As = (e, t, n, r) => {
	K(e, t, n, r, "Transforms cannot be represented in JSON Schema");
}, js = (e, t, n, r) => {
	let i = n, a = e._zod.def, { minimum: o, maximum: s } = bs(e);
	typeof o == "number" && (i.minItems = o), typeof s == "number" && (i.maxItems = s), i.type = "array", i.items = q(a.element, t, {
		...r,
		path: [...r.path, "items"]
	});
};
function Ms(e) {
	let t = e._zod.def;
	return t.type === "pipe" && t.in._zod.traits.has("$ZodTransform") ? Ms(t.out) : t.type === "catch" ? Ms(t.innerType) : e._zod.optin;
}
var Ns = (e, t, n, r) => {
	let i = n, a = e._zod.def, o = a.shape;
	if (Object.getOwnPropertySymbols(o).length && K(e, t, i, r, "Symbol keys cannot be represented in JSON Schema")) return;
	i.type = "object", i.properties = {};
	for (let e in o) A(i.properties, e, q(o[e], t, {
		...r,
		path: [
			...r.path,
			"properties",
			e
		]
	}));
	let s = [];
	for (let e of Object.keys(o)) {
		let n = a.shape[e];
		(t.io === "input" ? Ms(n) === void 0 : n._zod.optout === void 0) && s.push(e);
	}
	s.length > 0 && (i.required = s), a.catchall?._zod.def.type === "never" ? i.additionalProperties = !1 : a.catchall ? a.catchall && (i.additionalProperties = q(a.catchall, t, {
		...r,
		path: [...r.path, "additionalProperties"]
	})) : t.io === "output" && (i.additionalProperties = !1);
}, Ps = (e, t, n, r) => {
	let i = e._zod.def, a = i.inclusive === !1, o = i.options.map((e, n) => q(e, t, {
		...r,
		path: [
			...r.path,
			a ? "oneOf" : "anyOf",
			n
		]
	}));
	a ? n.oneOf = o : n.anyOf = o;
}, Fs = (e, t, n, r) => {
	let i = e._zod.def, a = q(i.left, t, {
		...r,
		path: [
			...r.path,
			"allOf",
			0
		]
	}), o = q(i.right, t, {
		...r,
		path: [
			...r.path,
			"allOf",
			1
		]
	}), s = (e) => "allOf" in e && Object.keys(e).length === 1, c = [...s(a) ? a.allOf : [a], ...s(o) ? o.allOf : [o]];
	n.allOf = c, t.intersections.push(c);
};
function Is(e, t, n) {
	if (t.$ref) {
		if (n.has(t)) return t;
		n.add(t);
		let r = e.get(t)?.def;
		if (!r) return t;
		let i = Is(e, r, n);
		return i === r ? t : i;
	}
	for (let r of ["anyOf", "oneOf"]) {
		let i = t[r];
		if (!Array.isArray(i)) continue;
		let a = i.map((t) => Is(e, t, n));
		a.some((e, t) => e !== i[t]) && (t = {
			...t,
			[r]: a
		});
	}
	let r = Array.isArray(t.type) ? t.type : [t.type], i = !r.includes("string") && r.some((e) => e === "number" || e === "integer"), a = t.enum ?? (t.const === void 0 ? void 0 : [t.const]);
	if (!i && !a?.some((e) => typeof e == "number")) return t;
	let { minimum: o, maximum: s, exclusiveMinimum: c, exclusiveMaximum: l, multipleOf: u, format: d, id: f, ...p } = t;
	return p.enum ? p.enum = p.enum.map((e) => typeof e == "number" ? String(e) : e) : typeof p.const == "number" && (p.const = String(p.const)), i && (p.type = "string", a || (p.pattern = (r.includes("number") ? zr : Rr).source)), p;
}
var Ls = /* @__PURE__ */ new WeakMap();
function Rs(e) {
	let t = /* @__PURE__ */ new Map();
	for (let n of e.seen.values()) n.def && !t.has(n.schema) && t.set(n.schema, n);
	let n = /* @__PURE__ */ new Map();
	for (let r of Ls.get(e) ?? []) {
		let i = e.seen.get(r), a = (i?.def ?? i?.schema)?.propertyNames;
		if (!a || a === !0 || n.has(a)) continue;
		let o = Is(t, a, /* @__PURE__ */ new Set());
		o !== a && n.set(a, o);
	}
	if (n.size) for (let t of e.seen.values()) for (let e of [t.schema, t.def]) {
		let t = e && n.get(e.propertyNames);
		t && (e.propertyNames = t);
	}
}
var zs = (e, t, n, r) => {
	let i = n, a = e._zod.def;
	i.type = "object";
	let o = a.keyType, s = bs(o).patterns;
	if (a.mode === "loose" && s && s.size > 0) {
		let e = q(a.valueType, t, {
			...r,
			path: [
				...r.path,
				"patternProperties",
				"*"
			]
		});
		i.patternProperties = {};
		for (let t of s) A(i.patternProperties, Cs(t).source, e);
	} else {
		if (t.target === "draft-07" || t.target === "draft-2020-12") {
			i.propertyNames = q(a.keyType, t, {
				...r,
				path: [...r.path, "propertyNames"]
			});
			let n = Ls.get(t);
			n || (n = [], Ls.set(t, n), t.deferred.push(() => Rs(t))), n.push(e);
		}
		i.additionalProperties = q(a.valueType, t, {
			...r,
			path: [...r.path, "additionalProperties"]
		});
	}
	let c = o._zod.values, l = t.io === "input" && Ms(a.valueType) !== void 0;
	if (c && !a.partial && !l) {
		let e = [...c].filter((e) => typeof e == "string" || typeof e == "number");
		e.length > 0 && (i.required = e.map(String));
	}
}, Bs = (e, t, n, r) => {
	let i = e._zod.def, a = q(i.innerType, t, r), o = t.seen.get(e);
	t.target === "openapi-3.0" ? (o.ref = i.innerType, n.nullable = !0) : n.anyOf = [a, { type: "null" }];
}, Vs = (e, t, n, r) => {
	let i = e._zod.def;
	q(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
}, Hs = Symbol();
function Us(e, t, n, r, i) {
	let a = !1, o = JSON.stringify(e, (e, t) => typeof t == "bigint" ? (a = !0, null) : t);
	return a ? (K(t, n, r, i, "BigInt defaults cannot be represented in JSON Schema"), Hs) : JSON.parse(o);
}
var Ws = (e, t, n, r) => {
	let i = e._zod.def;
	q(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
	let o = Us(i.defaultValue, e, t, n, r);
	o !== Hs && (n.default = o);
}, Gs = (e, t, n, r) => {
	let i = e._zod.def;
	q(i.innerType, t, r);
	let a = t.seen.get(e);
	if (a.ref = i.innerType, t.io !== "input") return;
	let o = Us(i.defaultValue, e, t, n, r);
	o !== Hs && (n._prefault = o);
}, Ks = (e, t, n, r) => {
	let i = e._zod.def;
	q(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
	let o;
	try {
		o = i.catchValue(void 0);
	} catch {
		K(e, t, n, r, "Dynamic catch values are not supported in JSON Schema");
		return;
	}
	n.default = o;
}, qs = (e, t, n, r) => {
	let i = e._zod.def, a = i.in._zod.traits.has("$ZodTransform"), o = t.io === "input" ? a ? i.out : i.in : i.out;
	q(o, t, r);
	let s = t.seen.get(e);
	s.ref = o;
}, Js = (e, t, n, r) => {
	let i = e._zod.def;
	q(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType, n.readOnly = !0;
}, Ys = (e, t, n, r) => {
	let i = e._zod.def;
	q(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
}, Xs = /* @__PURE__ */ new WeakSet([Object.prototype, Error.prototype]);
function Zs(e, t, n) {
	Object.defineProperty(e, t, {
		configurable: !0,
		enumerable: !1,
		get() {
			let e = n(this);
			return Object.defineProperty(this, t, {
				value: e,
				configurable: !0,
				writable: !0
			}), e;
		},
		set(e) {
			Object.defineProperty(this, t, {
				value: e,
				configurable: !0,
				writable: !0
			});
		}
	});
}
var Y = /*@__PURE__*/ z("ZodError", (e, t) => {
	Vn.init(e, t), e.name = "ZodError";
	let n = Object.getPrototypeOf(e);
	Xs.has(n) || (Xs.add(n), Zs(n, "format", (e) => (t) => Wn(e, t)), Zs(n, "flatten", (e) => (t) => Un(e, t)), Zs(n, "addIssue", (e) => (t) => {
		e.issues.push(t), e.message = JSON.stringify(e.issues, jt, 2);
	}), Zs(n, "addIssues", (e) => (t) => {
		e.issues.push(...t), e.message = JSON.stringify(e.issues, jt, 2);
	}), Object.defineProperty(n, "isEmpty", {
		configurable: !0,
		enumerable: !1,
		get() {
			return this.issues.length === 0;
		}
	}));
}, void 0, { Parent: Error }), Qs = /* @__PURE__ */ Kn(Y), $s = /* @__PURE__ */ qn(Y), ec = /* @__PURE__ */ Jn(Y), tc = /* @__PURE__ */ Xn(Y), nc = /* @__PURE__ */ nr(Y), rc = /* @__PURE__ */ rr(Y), ic = /* @__PURE__ */ ir(Y), ac = /* @__PURE__ */ ar(Y), oc = /* @__PURE__ */ or(Y), sc = /* @__PURE__ */ sr(Y), cc = /* @__PURE__ */ cr(Y), lc = /* @__PURE__ */ lr(Y);
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/classic/schemas.js
function uc() {
	V.localeError || H(Ja());
}
function dc() {
	V.memoizer || H({ memoizer: Ga() });
}
var X = /*@__PURE__*/ z("ZodType", (e, t) => (uc(), W.init(e, t), e.def = t, e.type = t.type, e), {
	check(...e) {
		let t = this.def;
		return this.clone(M(t, { checks: [...t.checks ?? [], ...e.map((e) => typeof e == "function" ? { _zod: {
			check: e,
			def: { check: "custom" },
			onattach: []
		} } : e)] }), { parent: !0 });
	},
	with(...e) {
		return this.check(...e);
	},
	clone(e, t) {
		return N(this, e, t);
	},
	brand() {
		return this;
	},
	register(e, t) {
		return e.add(this, t), this;
	},
	refine(e, t) {
		return this.check(Cl(e, t));
	},
	superRefine(e, t) {
		return this.check(wl(e, t));
	},
	overwrite(e) {
		return this.check(/* @__PURE__ */ Bo(e));
	},
	optional() {
		return al(this);
	},
	exactOptional() {
		return sl(this);
	},
	nullable() {
		return ll(this);
	},
	nullish() {
		return al(ll(this));
	},
	nonoptional(e) {
		return hl(this, e);
	},
	array() {
		return Wc(this);
	},
	or(e) {
		return qc([this, e]);
	},
	and(e) {
		return Yc(this, e);
	},
	transform(e) {
		return yl(this, rl(e));
	},
	default(e) {
		return dl(this, e);
	},
	prefault(e) {
		return pl(this, e);
	},
	catch(e) {
		return _l(this, e);
	},
	pipe(e) {
		return yl(this, e);
	},
	readonly() {
		return xl(this);
	},
	describe(e) {
		let t = this.clone();
		return Qa.add(t, { description: e }), t;
	},
	meta(...e) {
		if (e.length === 0) return Qa.get(this);
		let t = this.clone();
		return Qa.add(t, e[0]), t;
	},
	isOptional() {
		return this.safeParse(void 0).success;
	},
	isNullable() {
		return this.safeParse(null).success;
	},
	apply(e, ...t) {
		return t.length === 0 ? e(this) : e(this, ...t);
	},
	get "~standard"() {
		return xn(this, "~standard", {
			...ai(this),
			jsonSchema: {
				input: cs(this, "input"),
				output: cs(this, "output")
			}
		});
	},
	set "~standard"(e) {
		L(this, "~standard", e);
	},
	parse: function e(t, n) {
		return Qs(this, t, n, { callee: e });
	},
	parseAsync: async function e(t, n) {
		return await $s(this, t, n, { callee: e });
	},
	safeParse(e, t) {
		return ec(this, e, t);
	},
	async safeParseAsync(e, t) {
		return tc(this, e, t);
	},
	get spa() {
		return this?.safeParseAsync;
	},
	set spa(e) {
		L(this, "spa", e);
	},
	validate(e, t) {
		return $n(this, e, t);
	},
	validateAsync(e, t) {
		return tr(this, e, t);
	},
	encode: function e(t, n) {
		return nc(this, t, n, { callee: e });
	},
	decode: function e(t, n) {
		return rc(this, t, n, { callee: e });
	},
	encodeAsync: async function e(t, n) {
		return await ic(this, t, n, { callee: e });
	},
	decodeAsync: async function e(t, n) {
		return await ac(this, t, n, { callee: e });
	},
	safeEncode(e, t) {
		return oc(this, e, t);
	},
	safeDecode(e, t) {
		return sc(this, e, t);
	},
	async safeEncodeAsync(e, t) {
		return cc(this, e, t);
	},
	async safeDecodeAsync(e, t) {
		return lc(this, e, t);
	},
	toJSONSchema(e) {
		return ss(this, {})(e);
	},
	get description() {
		return Qa.get(this)?.description;
	},
	get _def() {
		return this._zod.def;
	}
}), fc = /*@__PURE__*/ z("_ZodString", (e, t) => {
	oi.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => ws(e, t, n, r);
}, /*@__PURE__*/ Sn({
	format: (e) => bs(e).format ?? null,
	minLength: (e) => bs(e).minimum ?? null,
	maxLength: (e) => bs(e).maximum ?? null
}, {
	regex(...e) {
		return this.check(/* @__PURE__ */ Po(...e));
	},
	includes(...e) {
		return this.check(/* @__PURE__ */ Lo(...e));
	},
	startsWith(...e) {
		return this.check(/* @__PURE__ */ Ro(...e));
	},
	endsWith(...e) {
		return this.check(/* @__PURE__ */ zo(...e));
	},
	min(...e) {
		return this.check(/* @__PURE__ */ Mo(...e));
	},
	max(...e) {
		return this.check(/* @__PURE__ */ jo(...e));
	},
	length(...e) {
		return this.check(/* @__PURE__ */ No(...e));
	},
	nonempty(...e) {
		return this.check(/* @__PURE__ */ Mo(1, ...e));
	},
	lowercase(e) {
		return this.check(/* @__PURE__ */ Fo(e));
	},
	uppercase(e) {
		return this.check(/* @__PURE__ */ Io(e));
	},
	trim() {
		return this.check(/* @__PURE__ */ Ho());
	},
	normalize(...e) {
		return this.check(/* @__PURE__ */ Vo(...e));
	},
	toLowerCase() {
		return this.check(/* @__PURE__ */ Uo());
	},
	toUpperCase() {
		return this.check(/* @__PURE__ */ Wo());
	},
	slugify() {
		return this.check(/* @__PURE__ */ Go());
	}
})), pc = /*@__PURE__*/ z("ZodString", (e, t) => {
	oi.init(e, t), fc.init(e, t);
}, {
	email(e) {
		return this.check(/* @__PURE__ */ to(vc, e));
	},
	url(e) {
		return this.check(/* @__PURE__ */ so(xc, e));
	},
	jwt(e) {
		return this.check(/* @__PURE__ */ Co(Ic, e));
	},
	emoji(e) {
		return this.check(/* @__PURE__ */ co(Sc, e));
	},
	guid(e) {
		return this.check(/* @__PURE__ */ no(yc, e));
	},
	uuid(e) {
		return this.check(/* @__PURE__ */ ro(bc, e));
	},
	uuidv4(e) {
		return this.check(/* @__PURE__ */ io(bc, e));
	},
	uuidv6(e) {
		return this.check(/* @__PURE__ */ ao(bc, e));
	},
	uuidv7(e) {
		return this.check(/* @__PURE__ */ oo(bc, e));
	},
	nanoid(e) {
		return this.check(/* @__PURE__ */ lo(Cc, e));
	},
	cuid(e) {
		return this.check(/* @__PURE__ */ uo(wc, e));
	},
	cuid2(e) {
		return this.check(/* @__PURE__ */ fo(Tc, e));
	},
	ulid(e) {
		return this.check(/* @__PURE__ */ po(Ec, e));
	},
	base64(e) {
		return this.check(/* @__PURE__ */ bo(Nc, e));
	},
	base64url(e) {
		return this.check(/* @__PURE__ */ xo(Pc, e));
	},
	xid(e) {
		return this.check(/* @__PURE__ */ mo(Dc, e));
	},
	ksuid(e) {
		return this.check(/* @__PURE__ */ ho(Oc, e));
	},
	ipv4(e) {
		return this.check(/* @__PURE__ */ go(kc, e));
	},
	ipv6(e) {
		return this.check(/* @__PURE__ */ _o(Ac, e));
	},
	cidrv4(e) {
		return this.check(/* @__PURE__ */ vo(jc, e));
	},
	cidrv6(e) {
		return this.check(/* @__PURE__ */ yo(Mc, e));
	},
	e164(e) {
		return this.check(/* @__PURE__ */ So(Fc, e));
	},
	datetime(e) {
		return this.check(/* @__PURE__ */ wo(mc, e));
	},
	date(e) {
		return this.check(/* @__PURE__ */ To(hc, e));
	},
	time(e) {
		return this.check(/* @__PURE__ */ Eo(gc, e));
	},
	duration(e) {
		return this.check(/* @__PURE__ */ Do(_c, e));
	}
});
function Z(e) {
	return /* @__PURE__ */ eo(pc, e);
}
var Q = /*@__PURE__*/ z("ZodStringFormat", (e, t) => {
	G.init(e, t), fc.init(e, t);
}), mc = /*@__PURE__*/ z("ZodISODateTime", (e, t) => {
	Ti.init(e, t), Q.init(e, t);
}), hc = /*@__PURE__*/ z("ZodISODate", (e, t) => {
	Ei.init(e, t), Q.init(e, t);
}), gc = /*@__PURE__*/ z("ZodISOTime", (e, t) => {
	Di.init(e, t), Q.init(e, t);
}), _c = /*@__PURE__*/ z("ZodISODuration", (e, t) => {
	Oi.init(e, t), Q.init(e, t);
}), vc = /*@__PURE__*/ z("ZodEmail", (e, t) => {
	li.init(e, t), Q.init(e, t);
}), yc = /*@__PURE__*/ z("ZodGUID", (e, t) => {
	si.init(e, t), Q.init(e, t);
}), bc = /*@__PURE__*/ z("ZodUUID", (e, t) => {
	ci.init(e, t), Q.init(e, t);
}), xc = /*@__PURE__*/ z("ZodURL", (e, t) => {
	_i.init(e, t), Q.init(e, t);
}), Sc = /*@__PURE__*/ z("ZodEmoji", (e, t) => {
	vi.init(e, t), Q.init(e, t);
}), Cc = /*@__PURE__*/ z("ZodNanoID", (e, t) => {
	yi.init(e, t), Q.init(e, t);
}), wc = /*@__PURE__*/ z("ZodCUID", (e, t) => {
	bi.init(e, t), Q.init(e, t);
}), Tc = /*@__PURE__*/ z("ZodCUID2", (e, t) => {
	xi.init(e, t), Q.init(e, t);
}), Ec = /*@__PURE__*/ z("ZodULID", (e, t) => {
	Si.init(e, t), Q.init(e, t);
}), Dc = /*@__PURE__*/ z("ZodXID", (e, t) => {
	Ci.init(e, t), Q.init(e, t);
}), Oc = /*@__PURE__*/ z("ZodKSUID", (e, t) => {
	wi.init(e, t), Q.init(e, t);
}), kc = /*@__PURE__*/ z("ZodIPv4", (e, t) => {
	ki.init(e, t), Q.init(e, t);
}), Ac = /*@__PURE__*/ z("ZodIPv6", (e, t) => {
	Mi.init(e, t), Q.init(e, t);
}), jc = /*@__PURE__*/ z("ZodCIDRv4", (e, t) => {
	Ni.init(e, t), Q.init(e, t);
}), Mc = /*@__PURE__*/ z("ZodCIDRv6", (e, t) => {
	Fi.init(e, t), Q.init(e, t);
}), Nc = /*@__PURE__*/ z("ZodBase64", (e, t) => {
	Ri.init(e, t), Q.init(e, t);
}), Pc = /*@__PURE__*/ z("ZodBase64URL", (e, t) => {
	Vi.init(e, t), Q.init(e, t);
}), Fc = /*@__PURE__*/ z("ZodE164", (e, t) => {
	Hi.init(e, t), Q.init(e, t);
}), Ic = /*@__PURE__*/ z("ZodJWT", (e, t) => {
	Wi.init(e, t), Q.init(e, t);
}), Lc = /*@__PURE__*/ z("ZodBoolean", (e, t) => {
	Gi.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ts(e, t, n, r);
});
function Rc(e) {
	return /* @__PURE__ */ Oo(Lc, e);
}
var zc = /*@__PURE__*/ z("ZodUnknown", (e, t) => {
	Ki.init(e, t), X.init(e, t), e._zod.processJSONSchema = (e, t, n) => void 0;
});
function Bc() {
	return /* @__PURE__ */ ko(zc);
}
var Vc = /*@__PURE__*/ z("ZodNever", (e, t) => {
	qi.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Es(e, t, n, r);
});
function Hc(e) {
	return /* @__PURE__ */ Ao(Vc, e);
}
var Uc = /*@__PURE__*/ z("ZodArray", (e, t) => {
	dc(), Zi.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => js(e, t, n, r), e.element = t.element;
}, {
	min(e, t) {
		return this.check(/* @__PURE__ */ Mo(e, t));
	},
	nonempty(e) {
		return this.check(/* @__PURE__ */ Mo(1, e));
	},
	max(e, t) {
		return this.check(/* @__PURE__ */ jo(e, t));
	},
	length(e, t) {
		return this.check(/* @__PURE__ */ No(e, t));
	},
	unwrap() {
		return this.element;
	}
});
function Wc(e, t) {
	return /* @__PURE__ */ Ko(Uc, e, t);
}
var Gc = /*@__PURE__*/ z("ZodObject", (e, t) => {
	dc(), ra.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ns(e, t, n, r), On(e, "shape", (e) => e._zod.def.shape, !1);
}, {
	keyof() {
		return $c(Object.keys(this._zod.def.shape));
	},
	catchall(e) {
		return this.clone(M(this._zod.def, { catchall: e }));
	},
	passthrough() {
		return this.clone(M(this._zod.def, { catchall: Bc() }));
	},
	loose() {
		return this.clone(M(this._zod.def, { catchall: Bc() }));
	},
	strict() {
		return this.clone(M(this._zod.def, { catchall: Hc() }));
	},
	strip() {
		return this.clone(M(this._zod.def, { catchall: void 0 }));
	},
	extend(e) {
		return rn(this, e);
	},
	safeExtend(e) {
		return on(this, e);
	},
	merge(e) {
		return sn(this, e);
	},
	pick(e) {
		return en(this, e);
	},
	omit(e) {
		return nn(this, e);
	},
	partial(...e) {
		return cn(il, this, e[0]);
	},
	exactPartial(...e) {
		return cn(ol, this, e[0], "exactPartial");
	},
	required(...e) {
		return ln(ml, this, e[0]);
	}
});
function $(e, t) {
	return new Gc({
		type: "object",
		shape: e ?? {},
		...P(t)
	});
}
var Kc = /*@__PURE__*/ z("ZodUnion", (e, t) => {
	aa.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ps(e, t, n, r), e.options = t.options;
});
function qc(e, t) {
	return new Kc({
		type: "union",
		options: e,
		...P(t)
	});
}
var Jc = /*@__PURE__*/ z("ZodIntersection", (e, t) => {
	oa.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Fs(e, t, n, r);
});
function Yc(e, t) {
	return new Jc({
		type: "intersection",
		left: e,
		right: t
	});
}
var Xc = /*@__PURE__*/ z("ZodRecord", (e, t) => {
	dc(), la.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => zs(e, t, n, r), e.keyType = t.keyType, e.valueType = t.valueType;
});
function Zc(e, t, n) {
	return new Xc({
		type: "record",
		keyType: e,
		valueType: t,
		...P(n),
		partial: !0
	});
}
var Qc = /*@__PURE__*/ z("ZodEnum", (e, t) => {
	ua.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ds(e, t, n, r), e.enum = t.entries, e.options = [...e._zod.values];
	let n = new Set(Object.keys(t.entries));
	e.extract = (e, r) => {
		let i = {};
		for (let r of e) if (n.has(r)) i[r] = t.entries[r];
		else throw Error(`Key ${r} not found in enum`);
		return new Qc({
			...t,
			checks: [],
			...P(r),
			entries: i
		});
	}, e.exclude = (e, r) => {
		let i = { ...t.entries };
		for (let t of e) if (n.has(t)) delete i[t];
		else throw Error(`Key ${t} not found in enum`);
		return new Qc({
			...t,
			checks: [],
			...P(r),
			entries: i
		});
	};
});
function $c(e, t) {
	return new Qc({
		type: "enum",
		entries: Array.isArray(e) ? Object.fromEntries(e.map((e) => [e, e])) : e,
		...P(t)
	});
}
var el = /*@__PURE__*/ z("ZodLiteral", (e, t) => {
	da.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Os(e, t, n, r), e.values = new Set(t.values), Object.defineProperty(e, "value", { get() {
		if (t.values.length > 1) throw Error("This schema contains multiple valid literal values. Use `.values` instead.");
		return t.values[0];
	} });
});
function tl(e, t) {
	return new el({
		type: "literal",
		values: Array.isArray(e) ? e : [e],
		...P(t)
	});
}
var nl = /*@__PURE__*/ z("ZodTransform", (e, t) => {
	dc(), fa.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => As(e, t, n, r), e._zod.parse = (n, r) => {
		if (r.direction === "backward") throw new Fn(e.constructor.name);
		n.addIssue = (r) => {
			if (typeof r == "string") n.issues.push(yn(r, n.value, t));
			else {
				let t = r;
				t.fatal && (t.continue = !1), t.code ??= "custom", "input" in t || (t.input = n.value), t.inst ??= e, n.issues.push(yn(t));
			}
		};
		let i = t.transform(n.value, n);
		return i instanceof Promise ? i.then((e) => (n.value = e, n)) : (n.value = i, n);
	};
});
function rl(e) {
	return new nl({
		type: "transform",
		transform: e
	});
}
var il = /*@__PURE__*/ z("ZodOptional", (e, t) => {
	ma.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ys(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function al(e) {
	return new il({
		type: "optional",
		innerType: e
	});
}
var ol = /*@__PURE__*/ z("ZodExactOptional", (e, t) => {
	ha.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ys(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function sl(e) {
	return new ol({
		type: "optional",
		innerType: e
	});
}
var cl = /*@__PURE__*/ z("ZodNullable", (e, t) => {
	ga.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Bs(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function ll(e) {
	return new cl({
		type: "nullable",
		innerType: e
	});
}
var ul = /*@__PURE__*/ z("ZodDefault", (e, t) => {
	_a.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ws(e, t, n, r), e.unwrap = () => e._zod.def.innerType, e.removeDefault = e.unwrap;
});
function dl(e, t) {
	return new ul({
		type: "default",
		innerType: e,
		get defaultValue() {
			return typeof t == "function" ? t() : qt(t);
		}
	});
}
var fl = /*@__PURE__*/ z("ZodPrefault", (e, t) => {
	ya.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Gs(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function pl(e, t) {
	return new fl({
		type: "prefault",
		innerType: e,
		get defaultValue() {
			return typeof t == "function" ? t() : qt(t);
		}
	});
}
var ml = /*@__PURE__*/ z("ZodNonOptional", (e, t) => {
	ba.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Vs(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function hl(e, t) {
	return new ml({
		type: "nonoptional",
		innerType: e,
		...P(t)
	});
}
var gl = /*@__PURE__*/ z("ZodCatch", (e, t) => {
	Ca.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ks(e, t, n, r), e.unwrap = () => e._zod.def.innerType, e.removeCatch = e.unwrap;
});
function _l(e, t) {
	return new gl({
		type: "catch",
		innerType: e,
		catchValue: typeof t == "function" ? t : An(t)
	});
}
var vl = /*@__PURE__*/ z("ZodPipe", (e, t) => {
	wa.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => qs(e, t, n, r), e.in = t.in, e.out = t.out;
});
function yl(e, t) {
	return new vl({
		type: "pipe",
		in: e,
		out: t
	});
}
var bl = /*@__PURE__*/ z("ZodReadonly", (e, t) => {
	Ea.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => Js(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function xl(e) {
	return new bl({
		type: "readonly",
		innerType: e
	});
}
var Sl = /*@__PURE__*/ z("ZodCustom", (e, t) => {
	Oa.init(e, t), X.init(e, t), e._zod.processJSONSchema = (t, n, r) => ks(e, t, n, r);
});
function Cl(e, t = {}) {
	return /* @__PURE__ */ qo(Sl, e, t);
}
function wl(e, t) {
	return /* @__PURE__ */ Jo(e, t);
}
// studio-src/gate-schemas.ts
var Tl = $({
	code_id: Z(),
	label: Z().nullable(),
	created_at: Z(),
	expires_at: Z().nullable()
}), El = $({
	enabled: Rc(),
	codes: Wc(Tl)
}), Dl = $({ enabled: Rc() }), Ol = $({
	code: Z(),
	code_id: Z(),
	expires_at: Z().nullable()
}), kl = $({ status: tl("revoked") });
// studio-src/gate-client.ts
function Al(e, t) {
	return `${e}/gates/${encodeURIComponent(t)}`;
}
function jl(e, t, n, r) {
	return e(Al(t, n), El, { signal: r });
}
function Ml(e, t, n, r) {
	return e(Al(t, n), Dl, {
		method: "PUT",
		body: { enabled: r }
	});
}
function Nl(e, t, n, r) {
	return e(`${Al(t, n)}/codes`, Ol, {
		method: "POST",
		body: {
			label: r.label,
			expires_at: r.expires_at
		}
	});
}
function Pl(e, t, n, r) {
	return e(`${Al(t, n)}/codes/${encodeURIComponent(r)}`, kl, { method: "DELETE" });
}
// studio-src/keys.ts
function Fl(e) {
	return [
		"channel-web",
		"entry-gate",
		e
	];
}
function Il(e) {
	return [
		"channel-web",
		"words",
		e
	];
}
// studio-src/MintEntryCodeDialog.tsx
var Ll = {
	margin: 0,
	fontSize: "var(--tai-text-sm)",
	color: "var(--tai-color-text-muted)"
}, Rl = {
	display: "flex",
	flexDirection: "column",
	gap: "var(--tai-space-4)"
};
function zl({ base: t, identity: n, onClose: r }) {
	let o = te(), l = le(), [u, d] = S(""), [f, p] = S(""), [m, h] = S(null), [g, ee] = S(null), y = wt({
		mutationFn: (e) => Nl(o.request, t, n, e),
		onSuccess: (e) => {
			ee(e), l.invalidateQueries({ queryKey: Fl(n) });
		}
	}), ne = g === null ? null : Ot(o.baseUrl, t, n, g.code);
	return /* @__PURE__ */ C(a, {
		title: "Mint entry code",
		open: !0,
		dismissable: g === null,
		onOpenChange: (e) => {
			e || r();
		},
		children: g !== null && ne !== null ? /* @__PURE__ */ w("div", {
			style: Rl,
			children: [
				/* @__PURE__ */ C(i, {
					value: g.code,
					label: "Entry code",
					caption: "This code is shown once — it cannot be shown again. Revoke and mint to get a new one."
				}),
				/* @__PURE__ */ C(i, {
					value: ne,
					label: "Chat link",
					caption: "Anyone who opens this link enters the gated route."
				}),
				/* @__PURE__ */ C("p", {
					style: Ll,
					children: g.expires_at === null ? "Never expires." : `Expires ${Tt(g.expires_at)}`
				}),
				/* @__PURE__ */ C("div", {
					style: {
						display: "flex",
						justifyContent: "flex-end"
					},
					children: /* @__PURE__ */ C(e, {
						type: "button",
						variant: "primary",
						onClick: r,
						children: "Done"
					})
				})
			]
		}) : /* @__PURE__ */ w("form", {
			"aria-label": "Mint entry code",
			onSubmit: (e) => {
				e.preventDefault(), h(null);
				let t = null;
				if (f !== "") {
					let e = new Date(f);
					if (e.getTime() <= Date.now()) {
						h("Expiry must be in the future.");
						return;
					}
					t = e.toISOString();
				}
				let n = u.trim();
				y.mutate({
					label: n === "" ? null : n,
					expires_at: t
				});
			},
			style: Rl,
			children: [
				/* @__PURE__ */ C(c, {
					label: "Label",
					description: "Optional. A human tag to tell codes apart.",
					children: /* @__PURE__ */ C(_, {
						value: u,
						placeholder: "e.g. newsletter",
						onChange: (e) => {
							d(e.target.value);
						}
					})
				}),
				/* @__PURE__ */ C(c, {
					label: "Expiry",
					description: "Optional. Leave blank for a code that never expires.",
					error: m ?? void 0,
					children: /* @__PURE__ */ C(_, {
						type: "datetime-local",
						value: f,
						onChange: (e) => {
							p(e.target.value);
						}
					})
				}),
				y.isError ? /* @__PURE__ */ C(s, { message: v(y.error) }) : null,
				/* @__PURE__ */ w("div", {
					style: {
						display: "flex",
						justifyContent: "flex-end",
						gap: "var(--tai-space-3)"
					},
					children: [/* @__PURE__ */ C(e, {
						type: "button",
						onClick: r,
						disabled: y.isPending,
						children: "Cancel"
					}), /* @__PURE__ */ C(e, {
						type: "submit",
						variant: "primary",
						pending: y.isPending,
						pendingLabel: "Minting",
						children: "Mint code"
					})]
				})
			]
		})
	});
}
// studio-src/query-client.ts
function Bl() {
	return new ht({ defaultOptions: {
		queries: { retry: !1 },
		mutations: { retry: !1 }
	} });
}
// studio-src/useEntryGate.ts
function Vl(e, t) {
	let n = te(), r = le(), [i, a] = S(!1), [o, s] = S(null), c = Ct({
		queryKey: Fl(t),
		queryFn: ({ signal: r }) => jl(n.request, e, t, r)
	}), l = () => {
		r.invalidateQueries({ queryKey: Fl(t) });
	}, u = wt({
		mutationFn: (r) => Ml(n.request, e, t, r),
		onSuccess: () => {
			a(!1), l();
		}
	});
	return {
		gate: c,
		toggleMutation: u,
		revokeMutation: wt({
			mutationFn: (r) => Pl(n.request, e, t, r),
			onSuccess: () => {
				s(null), l();
			}
		}),
		onToggle: (e) => {
			u.reset(), e && c.data?.codes.length === 0 ? a(!0) : u.mutate(e);
		},
		confirmEnable: i,
		setConfirmEnable: a,
		pendingRevoke: o,
		setPendingRevoke: s
	};
}
// studio-src/EntryGatePanel.tsx
var Hl = {
	display: "flex",
	alignItems: "center",
	justifyContent: "space-between",
	gap: "var(--tai-space-3)",
	margin: "0 0 var(--tai-space-4)"
}, Ul = {
	display: "flex",
	flexDirection: "column",
	gap: "var(--tai-space-4)"
}, Wl = {
	margin: 0,
	fontSize: "var(--tai-text-lg)"
};
function Gl() {
	return /* @__PURE__ */ w(t, { children: [/* @__PURE__ */ C("div", {
		style: Hl,
		children: /* @__PURE__ */ C("h2", {
			style: Wl,
			children: "Entry gate"
		})
	}), /* @__PURE__ */ C(o, {
		title: "Entry gate unavailable",
		description: "The web channel's routes are not mounted on this deployment, so its entry gate cannot be read or changed here. Load the web channel to manage entry codes."
	})] });
}
function Kl({ route: e }) {
	let t = ae(), [n] = S(Bl);
	return t === null ? /* @__PURE__ */ C(Gl, {}) : /* @__PURE__ */ C(ue, {
		client: n,
		children: /* @__PURE__ */ C(ql, {
			base: t,
			identity: e.our_identity
		})
	});
}
function ql({ base: i, identity: a }) {
	let [o, c] = S(!1), l = ne(`${i}/gates/{identity}`, "PUT"), d = ne(`${i}/gates/{identity}/codes`, "POST"), f = ne(`${i}/gates/{identity}/codes/{code_id}`, "DELETE"), { gate: p, toggleMutation: m, revokeMutation: h, onToggle: g, confirmEnable: _, setConfirmEnable: ee, pendingRevoke: y, setPendingRevoke: te } = Vl(i, a), b;
	return b = p.isPending ? /* @__PURE__ */ C(u, { height: 120 }) : p.isError ? /* @__PURE__ */ C(s, {
		message: v(p.error),
		onRetry: () => void p.refetch()
	}) : /* @__PURE__ */ w("div", {
		style: Ul,
		children: [
			/* @__PURE__ */ C(n, {
				label: "Require an entry code",
				checked: p.data.enabled,
				"aria-disabled": !l || m.isPending,
				onCheckedChange: g
			}),
			m.isError && !_ ? /* @__PURE__ */ C(s, { message: v(m.error) }) : null,
			/* @__PURE__ */ C(Dt, {
				codes: p.data.codes,
				onRevoke: f ? (e) => {
					h.reset(), te(e);
				} : null
			})
		]
	}), /* @__PURE__ */ w(t, { children: [
		/* @__PURE__ */ w("div", {
			style: Hl,
			children: [/* @__PURE__ */ C("h2", {
				style: Wl,
				children: "Entry gate"
			}), d ? /* @__PURE__ */ C(e, {
				variant: "primary",
				onClick: () => {
					c(!0);
				},
				children: "Mint entry code"
			}) : null]
		}),
		b,
		o ? /* @__PURE__ */ C(zl, {
			base: i,
			identity: a,
			onClose: () => {
				c(!1);
			}
		}) : null,
		_ ? /* @__PURE__ */ C(r, {
			title: "Turn on the entry gate",
			confirmLabel: "Turn on anyway",
			pendingLabel: "Turning on",
			confirmVariant: "primary",
			isPending: m.isPending,
			failure: {
				error: m.isError ? m.error : null,
				scope: "turn on entry gate"
			},
			onConfirm: () => {
				m.mutate(!0);
			},
			onClose: () => {
				m.reset(), ee(!1);
			},
			children: /* @__PURE__ */ C("p", {
				style: { margin: 0 },
				children: "No live codes exist, so nobody can enter this route until you mint one. Turn the gate on anyway?"
			})
		}) : null,
		y === null ? null : /* @__PURE__ */ C(r, {
			title: "Revoke entry code",
			confirmLabel: "Revoke code",
			pendingLabel: "Revoking",
			confirmVariant: "danger",
			isPending: h.isPending,
			failure: {
				error: h.isError ? h.error : null,
				scope: "revoke code"
			},
			onConfirm: () => {
				h.mutate(y);
			},
			onClose: () => {
				te(null);
			},
			children: /* @__PURE__ */ C("p", {
				style: { margin: 0 },
				children: "Revoke this code? New visitors can no longer enter with it. Anyone already let in keeps chatting until their session lapses. A revoked code cannot be restored — mint a new one."
			})
		})
	] });
}
// studio-src/words-schemas.ts
var Jl = $({
	heading: Z().optional(),
	text: Z().optional()
}), Yl = [
	{
		name: "not_a_navigation",
		label: "Not opened as a page",
		description: "The chat URL was loaded by something other than a top-level navigation (an embed or a script)."
	},
	{
		name: "link_invalid",
		label: "Link not valid",
		description: "The chat link's query parameters break a bound (a repeated name, a bad name, too long, too many)."
	},
	{
		name: "entry_refused",
		label: "Entry refused",
		description: "The route is gated and the link carries no live entry code."
	},
	{
		name: "page_unavailable",
		label: "Page unavailable",
		description: "The chat page bundle on the server cannot be served."
	}
], Xl = [
	{
		name: "session_ended",
		label: "Session ended",
		description: "The visitor's session is gone (HTTP 401)."
	},
	{
		name: "wrong_site",
		label: "Wrong site",
		description: "The request came from another site (HTTP 403)."
	},
	{
		name: "not_listening",
		label: "Not listening",
		description: "No route answers this chat (HTTP 404)."
	},
	{
		name: "already_answered",
		label: "Already answered",
		description: "The question was already answered (409)."
	},
	{
		name: "question_closed",
		label: "Question closed",
		description: "The question was withdrawn (409)."
	},
	{
		name: "question_expired",
		label: "Question expired",
		description: "The question's deadline passed before the answer landed (409)."
	},
	{
		name: "question_gone",
		label: "Question gone",
		description: "No pending question answers to the id for this visitor (404): unknown, ended, or another conversation's."
	},
	{
		name: "busy",
		label: "Busy",
		description: "The assistant is shedding load (HTTP 429 or 503)."
	},
	{
		name: "not_switched_on",
		label: "Not switched on",
		description: "The deployment runs no chat store (501)."
	},
	{
		name: "too_long",
		label: "Too long",
		description: "The request is over the size cap (HTTP 413). Token: {subject}."
	},
	{
		name: "not_sent",
		label: "Not sent",
		description: "The door refused the request's content (HTTP 400 or 422). Token: {subject}."
	},
	{
		name: "failed",
		label: "Failed",
		description: "Any other failure of the door."
	},
	{
		name: "attachment_gone",
		label: "Attachment gone",
		description: "An attachment can no longer be sent with the message."
	},
	{
		name: "entry_refused",
		label: "Entry refused",
		description: "A new conversation was refused by the route's entry gate."
	},
	{
		name: "answer_refused",
		label: "Answer refused",
		description: "An answer was refused and may be given again, when the send set no sentence. Token: {reason}."
	},
	{
		name: "answer_retries_spent",
		label: "Answer retries spent",
		description: "The question's answers were refused or lost as often as a visitor may re-answer it; this answer was not taken. Drawn when the send set no sentence."
	},
	{
		name: "subject_message",
		label: "Subject: message",
		description: "The {subject} of a chat message."
	},
	{
		name: "subject_answer",
		label: "Subject: answer",
		description: "The {subject} of a question's answer."
	},
	{
		name: "subject_form",
		label: "Subject: form",
		description: "The {subject} of a form."
	},
	{
		name: "subject_request",
		label: "Subject: request",
		description: "The {subject} of any other request (a new conversation, the chat stream)."
	}
], Zl = $({
	page: Zc($c(Yl.map((e) => e.name)), Jl).optional(),
	transport: Zc($c(Xl.map((e) => e.name)), Z()).optional()
}), Ql = $({ status: tl("cleared") });
// studio-src/words-client.ts
function $l(e, t) {
	return `${e}/words/${encodeURIComponent(t)}`;
}
function eu(e) {
	return e instanceof Error && e.name === "ApiError" && e.status === 404;
}
async function tu(e, t, n, r) {
	try {
		return await e($l(t, n), Zl, { signal: r });
	} catch (e) {
		if (eu(e)) return null;
		throw e;
	}
}
function nu(e, t, n, r) {
	return e($l(t, n), Zl, {
		method: "PUT",
		body: r
	});
}
function ru(e, t, n) {
	return e($l(t, n), Ql, { method: "DELETE" });
}
// studio-src/WordsPanel.tsx
var iu = {
	display: "flex",
	alignItems: "center",
	justifyContent: "space-between",
	gap: "var(--tai-space-3)",
	margin: "0 0 var(--tai-space-4)"
}, au = {
	display: "flex",
	flexDirection: "column",
	gap: "var(--tai-space-4)"
}, ou = {
	display: "flex",
	alignItems: "center",
	gap: "var(--tai-space-3)"
}, su = {
	margin: 0,
	fontSize: "var(--tai-text-lg)"
}, cu = {
	margin: 0,
	fontSize: "var(--tai-text-md)"
}, lu = {
	margin: 0,
	color: "var(--tai-color-text-muted)"
}, uu = "No words are set for this route, so every page and sentence draws the built-in English.";
function du(e) {
	return `page.${e}.heading`;
}
function fu(e) {
	return `page.${e}.text`;
}
function pu(e) {
	return `transport.${e}`;
}
var mu = /* @__PURE__ */ new Set([...Yl.flatMap(({ name: e }) => [du(e), fu(e)]), ...Xl.map(({ name: e }) => pu(e))]);
function hu(e) {
	let t = {};
	for (let { name: n } of Yl) {
		let r = e?.page?.[n];
		t[du(n)] = r?.heading ?? "", t[fu(n)] = r?.text ?? "";
	}
	for (let { name: n } of Xl) t[pu(n)] = e?.transport?.[n] ?? "";
	return t;
}
function gu(e) {
	let t = {};
	for (let { name: n } of Yl) {
		let r = e[du(n)] ?? "", i = e[fu(n)] ?? "";
		(r !== "" || i !== "") && (t[n] = {
			...r === "" ? {} : { heading: r },
			...i === "" ? {} : { text: i }
		});
	}
	let n = {};
	for (let { name: t } of Xl) {
		let r = e[pu(t)] ?? "";
		r !== "" && (n[t] = r);
	}
	return {
		...Object.keys(t).length === 0 ? {} : { page: t },
		...Object.keys(n).length === 0 ? {} : { transport: n }
	};
}
var _u = "invalid request body: ";
function vu(e) {
	if (!(e instanceof Error) || e.name !== "ApiError" || e.status !== 422 || !e.message.startsWith(_u)) return null;
	let t = e.message.slice(22), n = [...t.matchAll(/(?:^|; )([a-z_]+(?:\.[a-z_]+)*): /g)].map((e) => ({
		path: e[1] ?? "",
		at: e.index,
		reasonAt: e.index + e[0].length
	}));
	if (n[0]?.at !== 0 || n.some(({ path: e }) => !mu.has(e))) return null;
	let r = {};
	return n.forEach(({ path: e, reasonAt: i }, a) => {
		r[e] = t.slice(i, n[a + 1]?.at);
	}), r;
}
function yu() {
	return /* @__PURE__ */ w(t, { children: [/* @__PURE__ */ C("div", {
		style: iu,
		children: /* @__PURE__ */ C("h2", {
			style: su,
			children: "Words"
		})
	}), /* @__PURE__ */ C(o, {
		title: "Words unavailable",
		description: "The web channel's routes are not mounted on this deployment, so a route's words cannot be read or changed here. Load the web channel to manage them."
	})] });
}
function bu({ route: e }) {
	let t = ae(), [n] = S(Bl);
	return t === null ? /* @__PURE__ */ C(yu, {}) : /* @__PURE__ */ C(ue, {
		client: n,
		children: /* @__PURE__ */ C(xu, {
			base: t,
			identity: e.our_identity
		})
	});
}
function xu({ base: e, identity: n }) {
	let r = te(), i = Ct({
		queryKey: Il(n),
		queryFn: ({ signal: t }) => tu(r.request, e, n, t)
	}), a;
	return a = i.isPending ? /* @__PURE__ */ C(u, { height: 240 }) : i.isError ? /* @__PURE__ */ C(s, {
		message: v(i.error),
		onRetry: () => void i.refetch()
	}) : /* @__PURE__ */ C(Su, {
		base: e,
		identity: n,
		stored: i.data
	}), /* @__PURE__ */ w(t, { children: [/* @__PURE__ */ C("div", {
		style: iu,
		children: /* @__PURE__ */ C("h2", {
			style: su,
			children: "Words"
		})
	}), a] });
}
function Su({ base: t, identity: n, stored: i }) {
	let a = te(), o = le(), l = ne(`${t}/words/{identity}`, "PUT"), u = ne(`${t}/words/{identity}`, "DELETE"), [d, f] = S(() => hu(i)), [p, m] = S({}), [h, g] = S(!1), [ee, y] = S(!1), b = wt({
		mutationFn: (e) => nu(a.request, t, n, e),
		onSuccess: (e) => {
			o.setQueryData(Il(n), e), f(hu(e)), g(!0);
		},
		onError: (e) => {
			let t = vu(e);
			t !== null && m(t);
		}
	}), x = wt({
		mutationFn: () => ru(a.request, t, n),
		onSuccess: () => {
			o.setQueryData(Il(n), null), f(hu(null)), m({}), g(!1), y(!1);
		}
	}), re = (e, t) => {
		f((n) => ({
			...n,
			[e]: t
		})), g(!1), m((t) => {
			if (!(e in t)) return t;
			let { [e]: n, ...r } = t;
			return r;
		});
	}, ie = (e, t, n) => /* @__PURE__ */ C(c, {
		label: t,
		...n === void 0 ? {} : { description: n },
		...p[e] === void 0 ? {} : { error: p[e] },
		children: /* @__PURE__ */ C(_, {
			value: d[e] ?? "",
			onChange: (t) => {
				re(e, t.target.value);
			}
		})
	}, e), ae = gu(d), oe = ae.page === void 0 && ae.transport === void 0;
	return /* @__PURE__ */ w("div", {
		style: au,
		children: [
			i === null ? /* @__PURE__ */ C("p", {
				style: lu,
				children: uu
			}) : null,
			/* @__PURE__ */ C("h3", {
				style: cu,
				children: "Refusal pages"
			}),
			/* @__PURE__ */ C("p", {
				style: lu,
				children: "The pages the chat link serves in place of the chat when it refuses a visit."
			}),
			Yl.map(({ name: e, label: t, description: n }) => [ie(du(e), `${t}: heading`, n), ie(fu(e), `${t}: text`)]),
			/* @__PURE__ */ C("h3", {
				style: cu,
				children: "Chat sentences"
			}),
			/* @__PURE__ */ C("p", {
				style: lu,
				children: "The sentences the chat draws when one of its requests is refused."
			}),
			Xl.map(({ name: e, label: t, description: n }) => ie(pu(e), t, n)),
			b.isError && vu(b.error) === null ? /* @__PURE__ */ C(s, { message: v(b.error) }) : null,
			/* @__PURE__ */ w("div", {
				style: ou,
				children: [
					l ? /* @__PURE__ */ C(e, {
						variant: "primary",
						pending: b.isPending,
						pendingLabel: "Saving",
						disabled: oe,
						onClick: () => {
							m({}), g(!1), b.mutate(ae);
						},
						children: "Save words"
					}) : null,
					i === null || !u ? null : /* @__PURE__ */ C(e, {
						variant: "danger",
						onClick: () => {
							x.reset(), y(!0);
						},
						children: "Clear words"
					}),
					/* @__PURE__ */ C("span", {
						role: "status",
						children: h ? "Words saved." : null
					})
				]
			}),
			ee ? /* @__PURE__ */ C(r, {
				title: "Clear the words",
				confirmLabel: "Clear words",
				pendingLabel: "Clearing",
				confirmVariant: "danger",
				isPending: x.isPending,
				failure: {
					error: x.isError ? x.error : null,
					scope: "clear words"
				},
				onConfirm: () => {
					x.mutate();
				},
				onClose: () => {
					x.reset(), y(!1);
				},
				children: /* @__PURE__ */ C("p", {
					style: { margin: 0 },
					children: "Every page and sentence of this route will draw the built-in English again."
				})
			}) : null
		]
	});
}
// studio-src/WebRoutePanel.tsx
function Cu(e) {
	return `${e}/gates`;
}
function wu(e) {
	return `${e}/words`;
}
var Tu = {
	display: "flex",
	flexDirection: "column",
	gap: "var(--tai-space-4)"
};
function Eu(e) {
	let t = ae(), { state: n } = b();
	if (n.status !== "ready") throw Error("the web route panel rendered without a ready capability projection");
	let { projection: r } = n, i = (e) => y(r) || ee(r, [e]), a = t === null || i(Cu(t)), o = t === null || i(wu(t));
	return /* @__PURE__ */ w("div", {
		style: Tu,
		children: [a ? /* @__PURE__ */ C(Kl, { ...e }) : null, o ? /* @__PURE__ */ C(bu, { ...e }) : null]
	});
}
// studio-src/index.tsx
function Du(e) {
	let t = e.routeBase("web");
	ie(t), e.registerRoutePanel({
		channel: "web",
		title: "Web chat",
		component: Eu,
		...t === null ? {} : { requiredCapabilities: { routes: [Cu(t), wu(t)] } }
	});
}
export { Du as register };
