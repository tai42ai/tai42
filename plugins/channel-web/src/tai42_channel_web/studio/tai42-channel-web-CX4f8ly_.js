import { Button as e, Card as t, Checkbox as n, ConfirmDialog as r, CopyField as i, Dialog as a, EmptyState as o, ErrorState as s, Field as c, FormReadyScope as l, NumberInput as u, ScrollRegion as d, Skeleton as f, Stack as p, TBody as m, TD as h, TH as g, THead as _, TR as v, Table as y, TextInput as ee, Textarea as te, coversAnyRoute as ne, errorMessage as re, isFullProjection as ie, useApi as ae, useCanWrite as oe, useCapabilities as se, useFormReadiness as ce } from "@tai42/studio-sdk";
import * as b from "react";
import { Fragment as le, useState as x } from "react";
import { Fragment as ue, jsx as S, jsxs as C } from "react/jsx-runtime";
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/util.js
function de(e) {
	let t = Object.values(e).filter((e) => typeof e == "number");
	return Object.entries(e).filter(([e, n]) => t.indexOf(+e) === -1).map(([e, t]) => t);
}
function w(e, t = "|") {
	return e.map((e) => Me(e)).join(t);
}
function fe(e, t) {
	return typeof t == "bigint" ? t.toString() : t;
}
var pe = class {
	constructor(e) {
		this._getter = e, this._value = void 0;
	}
	get value() {
		let e = this._getter;
		return e !== void 0 && (this._value = e(), this._getter = void 0), this._value;
	}
};
function me(e) {
	return new pe(e);
}
function he(e) {
	return e == null;
}
function ge(e) {
	let t = +!!e.startsWith("^"), n = e.endsWith("$") ? e.length - 1 : e.length;
	return e.slice(t, n);
}
function _e(e, t) {
	let n = e / t, r = Math.round(n), i = 4 * 2 ** -52 * Math.max(Math.abs(n), 1);
	return Math.abs(n - r) < i ? 0 : n - r;
}
function ve(e, t, n) {
	Object.defineProperty(e, t, {
		value: n,
		writable: !0,
		enumerable: !0,
		configurable: !0
	});
}
function ye(e) {
	let t = Object.getOwnPropertyDescriptor(e, "shape");
	return t?.get ? t.get.raw : t?.value;
}
function T(e) {
	return ye(e._zod.def) ?? e._zod.def.shape;
}
function be(e, t, n) {
	Object.defineProperty(e, t, {
		get() {
			let e = n();
			return ve(this, t, e), e;
		},
		enumerable: !0,
		configurable: !0
	});
}
function xe(e, t, n) {
	t in e ? ve(e, t, n) : e[t] = n;
}
function E(e, t, n, r) {
	let i = T(t);
	for (let a of n) {
		let n = Object.getOwnPropertyDescriptor(i, a);
		n.enumerable && (n.get ? be(e, a, () => {
			let e = t._zod.def.shape[a];
			return r ? r(e, a) : e;
		}) : xe(e, a, r ? r(n.value, a) : n.value));
	}
}
function Se(e, t) {
	for (let n of Reflect.ownKeys(t)) {
		let r = Object.getOwnPropertyDescriptor(t, n);
		r.enumerable && (r.get ? be(e, n, () => t[n]) : xe(e, n, r.value));
	}
}
function D(...e) {
	let t = {};
	for (let n of e) {
		let e = Object.getOwnPropertyDescriptors(n);
		Object.assign(t, e);
	}
	return Object.defineProperties({}, t);
}
function Ce(e) {
	return JSON.stringify(e);
}
function we(e) {
	return e.toLowerCase().trim().replace(/[^\w\s-]/g, "").replace(/[\s_-]+/g, "-").replace(/^-+|-+$/g, "");
}
var Te = "captureStackTrace" in Error ? Error.captureStackTrace : (...e) => {};
function Ee(e) {
	return typeof e == "object" && !!e && !Array.isArray(e);
}
var De = /* @__PURE__*/ me(() => {
	if (F.jitless || typeof navigator < "u" && navigator?.userAgent?.includes("Cloudflare")) return !1;
	try {
		return Function(""), !0;
	} catch {
		return !1;
	}
});
function Oe(e) {
	if (Ee(e) === !1) return !1;
	let t = e.constructor;
	if (t === void 0 || typeof t != "function") return !0;
	let n = t.prototype;
	return Ee(n) !== !1 && Object.prototype.hasOwnProperty.call(n, "isPrototypeOf") !== !1;
}
function ke(e) {
	return Oe(e) ? { ...e } : Array.isArray(e) ? [...e] : e instanceof Map ? new Map(e) : e instanceof Set ? new Set(e) : e;
}
var Ae = /* @__PURE__*/ new Set([
	"string",
	"number",
	"symbol"
]);
function je(e) {
	return e.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}
function O(e, t, n) {
	let r = new e._zod.constr(t ?? e._zod.def);
	return (!t || n?.parent) && (r._zod.parent = e), r;
}
function k(e) {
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
function Me(e) {
	return typeof e == "bigint" ? e.toString() + "n" : typeof e == "string" ? `"${e}"` : `${e}`;
}
function Ne(e) {
	return Object.keys(e).filter((t) => e[t]._zod.optin !== void 0 && e[t]._zod.optout === "optional");
}
var Pe = {
	safeint: [-(2 ** 53 - 1), 2 ** 53 - 1],
	int32: [-0x80000000, 0x7fffffff],
	uint32: [0, 0xffffffff],
	float32: [-34028234663852886e22, 34028234663852886e22],
	float64: [-Number.MAX_VALUE, Number.MAX_VALUE]
}, Fe = {
	int64: [/* @__PURE__*/ BigInt("-9223372036854775808"), /* @__PURE__*/ BigInt("9223372036854775807")],
	uint64: [/* @__PURE__*/ BigInt(0), /* @__PURE__*/ BigInt("18446744073709551615")]
};
function Ie(e, t) {
	let n = e._zod.def, r = n.checks;
	if (r && r.length > 0) throw Error(".pick() cannot be used on object schemas containing refinements");
	let i = {};
	return E(i, e, Le(e, t)), O(e, D(n, {
		shape: i,
		checks: []
	}));
}
function Le(e, t) {
	let n = T(e), r = [];
	for (let e of Reflect.ownKeys(t)) {
		if (!Object.getOwnPropertyDescriptor(n, e)?.enumerable) throw Error(`Unrecognized key: "${String(e)}"`);
		t[e] && r.push(e);
	}
	return r;
}
function Re(e, t) {
	let n = e._zod.def, r = n.checks;
	if (r && r.length > 0) throw Error(".omit() cannot be used on object schemas containing refinements");
	let i = new Set(Le(e, t)), a = {};
	return E(a, e, Reflect.ownKeys(T(e)).filter((e) => !i.has(e))), O(e, D(n, {
		shape: a,
		checks: []
	}));
}
function ze(e, t) {
	if (!Oe(t)) throw Error("Invalid input to extend: expected a plain object");
	let n = e._zod.def.checks;
	if (n && n.length > 0) {
		let n = T(e);
		for (let e of Reflect.ownKeys(t)) if (Object.getOwnPropertyDescriptor(n, e) !== void 0) throw Error("Cannot overwrite keys on object schemas containing refinements. Use `.safeExtend()` instead.");
	}
	return O(e, D(e._zod.def, { shape: Be(e, t) }));
}
function Be(e, t) {
	let n = {};
	return E(n, e, Reflect.ownKeys(T(e))), Se(n, t), n;
}
function Ve(e, t) {
	if (!Oe(t)) throw Error("Invalid input to safeExtend: expected a plain object");
	return O(e, D(e._zod.def, { shape: Be(e, t) }));
}
function He(e, t) {
	if (!t?._zod?.def) throw Error("Invalid input to merge: expected an object schema. To merge a plain shape, use `.extend()`.");
	if (e._zod.def.checks?.length) throw Error(".merge() cannot be used on object schemas containing refinements. Use .safeExtend() instead.");
	let n = {};
	return E(n, e, Reflect.ownKeys(T(e))), E(n, t, Reflect.ownKeys(T(t))), O(e, D(e._zod.def, {
		shape: n,
		get catchall() {
			return t._zod.def.catchall;
		},
		checks: t._zod.def.checks ?? []
	}));
}
function Ue(e, t, n, r = "partial") {
	let i = t._zod.def.checks;
	if (i && i.length > 0) throw Error(`.${r}() cannot be used on object schemas containing refinements`);
	let a = n ? new Set(Le(t, n)) : void 0, o = {};
	return E(o, t, Reflect.ownKeys(T(t)), e && ((t, n) => a && !a.has(n) ? t : new e({
		type: "optional",
		innerType: t
	}))), O(t, D(t._zod.def, {
		shape: o,
		checks: []
	}));
}
function We(e, t, n) {
	let r = n ? new Set(Le(t, n)) : void 0, i = {};
	return E(i, t, Reflect.ownKeys(T(t)), (t, n) => r && !r.has(n) ? t : new e({
		type: "nonoptional",
		innerType: t
	})), O(t, D(t._zod.def, { shape: i }));
}
function A(e, t = 0) {
	if (e.aborted === !0) return !0;
	for (let n = t; n < e.issues.length; n++) if (e.issues[n]?.continue !== !0) return !0;
	return !1;
}
function Ge(e, t = 0) {
	if (e.aborted === !0) return !0;
	for (let n = t; n < e.issues.length; n++) if (e.issues[n]?.continue === !1) return !0;
	return !1;
}
function Ke(e, t) {
	return t.map((t) => {
		var n;
		return (n = t).path ?? (n.path = []), t.path.unshift(e), t;
	});
}
function qe(e) {
	return typeof e == "string" ? e : e?.message;
}
function Je(e) {
	let t = [];
	for (let n of e ?? []) {
		let e = n._zod.def;
		if (!/_(length|size)$|_equals$/.test(e.check)) break;
		let r = e.maximum ?? e.length ?? e.size;
		r >= 0 && t.push([r, n]);
	}
	return t;
}
function Ye(e, t, n) {
	var r;
	for (let i = t; i < e.length; i++) (r = e[i]).schema ?? (r.schema = n);
}
function Xe(e, t, n) {
	var r;
	let i = e.inst?._zod?.traits;
	i?.has("$ZodType") && (i.has("$ZodCheck") ? (r = e).schema ?? (r.schema = e.inst) : e.schema = e.inst);
	let a = e.schema === e.inst ? void 0 : e.schema?._zod.def?.error, o = e.message ? e.message : qe(e.inst?._zod.def?.error?.(e)) ?? qe(a?.(e)) ?? qe(t?.error?.(e)) ?? qe(n.customError?.(e)) ?? qe(n.localeError?.(e)) ?? "Invalid input", s = {};
	for (let t of Object.keys(e)) t !== "inst" && t !== "schema" && t !== "continue" && t !== "input" && t !== "__proto__" && (s[t] = e[t]);
	return s.path ??= [], s.message = o, t?.reportInput && (s.input = e.input), s;
}
var Ze = /[\uD800-\uDBFF]/;
function Qe(e) {
	let t = e.length;
	if (!Ze.test(e)) return t;
	let n = t;
	for (let r = 0; r < t - 1; r++) (e.charCodeAt(r) & 64512) == 55296 && (e.charCodeAt(r + 1) & 64512) == 56320 && (n--, r++);
	return n;
}
function $e(e) {
	return Array.isArray(e) ? "array" : typeof e == "string" ? "string" : "unknown";
}
function et(e) {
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
function tt(...e) {
	let [t, n, r] = e;
	return typeof t == "string" ? {
		message: t,
		code: "custom",
		input: n,
		inst: r
	} : { ...t };
}
function nt(e, t) {
	for (let n in t) {
		let r = Object.getOwnPropertyDescriptor(t, n);
		r.get ? Object.defineProperty(e, n, {
			...r,
			enumerable: !1
		}) : at(e, n, r.value);
	}
}
function j(e, t, n, r = !0) {
	return Object.defineProperty(e, t, {
		configurable: !0,
		writable: !0,
		enumerable: r,
		value: n
	}), n;
}
function rt(e, t, n) {
	return j(e, t, n, !1);
}
/* @__NO_SIDE_EFFECTS__ */
function it(e, t) {
	for (let n in e) {
		let r = e[n];
		Object.defineProperty(t, n, {
			configurable: !0,
			enumerable: !0,
			get() {
				return j(this, n, r(this));
			},
			set(e) {
				j(this, n, e);
			}
		});
	}
	return t;
}
function at(e, t, n) {
	Object.defineProperty(e, t, {
		configurable: !0,
		get() {
			return this == null ? n : j(this, t, n.bind(this));
		},
		set(e) {
			j(this, t, e);
		}
	});
}
function ot(e, t) {
	let n = Object.getPrototypeOf(e);
	return t in n ? void 0 : n;
}
var st, ct = !1, lt = {
	configurable: !0,
	get() {
		ct = !0;
	}
};
function M(e, t, n) {
	let r = Object.getPrototypeOf(e._zod);
	t in r && st !== e._zod ? st = void 0 : (st = e._zod, Object.defineProperty(r, t, {
		configurable: !0,
		get() {
			Object.defineProperty(this, t, lt);
			let e = ct;
			ct = !1;
			try {
				let r = n(this);
				return ct ? delete this[t] : Object.defineProperty(this, t, {
					configurable: !0,
					writable: !0,
					value: r
				}), ct ||= e, r;
			} catch (n) {
				throw delete this[t], ct ||= e, n;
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
function ut(e, t, n, r) {
	let i = ot(e, t);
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
var dt = "~constantCatch";
function ft(e) {
	let t = () => e;
	return t[dt] = !0, t;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/core.js
var pt, mt = {
	value: void 0,
	enumerable: !1
}, ht = "captureStackTrace" in Error ? Error : null;
function gt(e) {
	let t = ht;
	if (t) {
		let n = t.stackTraceLimit;
		if (typeof n == "number") {
			try {
				t.stackTraceLimit = 0;
			} catch {
				return ht = null, new e();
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
function N(e, t, n, r) {
	function i(e) {
		this.def = e, this.constr = u, this.traits = /* @__PURE__ */ new Set();
	}
	i.prototype = {};
	let a = n, o = a && /* @__PURE__ */ new WeakSet();
	function s(n, r) {
		if (!n._zod) {
			mt.value = new i(r);
			try {
				Object.defineProperty(n, "_zod", mt);
			} finally {
				mt.value = void 0;
			}
		} else if (n._zod.traits.has(e)) return;
		if (n._zod.traits.add(e), t(n, r), o) {
			let e = Object.getPrototypeOf(n), t = n._zod.constr.prototype, r = e;
			for (; r && r !== t;) r = Object.getPrototypeOf(r);
			let i = r ?? e;
			o.has(i) || (o.add(i), nt(i, a));
		}
		let s = u.prototype;
		for (let e in s) Object.prototype.hasOwnProperty.call(s, e) && (e in n || (n[e] = s[e].bind(n)));
	}
	let c = r?.Parent ?? Object;
	class l extends c {}
	Object.defineProperty(l, "name", { value: e });
	function u(e) {
		let t = r?.Parent ? gt(l) : this;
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
var P = class extends Error {
	constructor() {
		super("Encountered Promise during synchronous parse. Use .parseAsync() instead.");
	}
}, _t = class extends Error {
	constructor(e) {
		super(`Encountered unidirectional transform during encode: ${e}`), this.name = "ZodEncodeError";
	}
};
(pt = globalThis).__zod_globalConfig ?? (pt.__zod_globalConfig = {});
var F = globalThis.__zod_globalConfig;
function I(e) {
	return e && Object.assign(F, e), F;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/errors.js
function vt() {
	let e = this._zod;
	return e.message ??= JSON.stringify(e.def, fe, 2), e.message;
}
function yt(e) {
	this._zod.message = e;
}
var bt = {
	get: vt,
	set: yt,
	enumerable: !0,
	configurable: !0
}, xt = {
	value: void 0,
	enumerable: !1
}, St = /* @__PURE__ */ new WeakSet([Object.prototype, Error.prototype]), Ct = /* @__PURE__ */ N("$ZodError", (e, t) => {
	e.name = "$ZodError", xt.value = t, Object.defineProperty(e, "issues", xt), xt.value = void 0, Object.defineProperty(e, "message", bt);
	let n = Object.getPrototypeOf(e);
	St.has(n) || (St.add(n), Object.defineProperty(n, "toString", {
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
function wt(e, t, n) {
	return Object.prototype.hasOwnProperty.call(e, t) || (t === "__proto__" ? Object.defineProperty(e, t, {
		value: n(),
		writable: !0,
		enumerable: !0,
		configurable: !0
	}) : e[t] = n()), e[t];
}
function Tt(e, t = (e) => e.message) {
	let n = {}, r = [];
	for (let i of e.issues) i.path.length > 0 ? wt(n, i.path[0], () => []).push(t(i)) : r.push(t(i));
	return {
		formErrors: r,
		fieldErrors: n
	};
}
function Et(e, t = (e) => e.message) {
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
function Dt(e, t) {
	return {
		callee: t?.callee ?? e,
		Err: t?.Err
	};
}
var Ot = (e) => {
	let t = (n, r, i, a) => {
		let o = i ? {
			...i,
			async: !1
		} : { async: !1 }, s = n._zod.run({
			value: r,
			issues: []
		}, o);
		if (s instanceof Promise) throw new P();
		if (s.issues.length) {
			let n = new ((a?.Err) ?? e)(s.issues.map((e) => Xe(e, o, I())));
			throw Te(n, a?.callee ?? t), n;
		}
		return s.value;
	};
	return t;
}, kt = (e) => {
	let t = async (n, r, i, a) => {
		let o = i ? {
			...i,
			async: !0
		} : { async: !0 }, s = n._zod.run({
			value: r,
			issues: []
		}, o);
		if (s instanceof Promise && (s = await s), s.issues.length) {
			let n = new ((a?.Err) ?? e)(s.issues.map((e) => Xe(e, o, I())));
			throw Te(n, a?.callee ?? t), n;
		}
		return s.value;
	};
	return t;
}, At = (e) => (t, n, r) => {
	let i = r ? {
		...r,
		async: !1
	} : { async: !1 }, a = t._zod.run({
		value: n,
		issues: []
	}, i);
	if (a instanceof Promise) throw new P();
	return a.issues.length ? jt(e, a.issues, i) : {
		success: !0,
		data: a.value
	};
};
function jt(e, t, n) {
	let r;
	return {
		success: !1,
		get error() {
			return r || (r = new e(t.map((e) => Xe(e, n, I()))), t = void 0, n = void 0), r;
		},
		set error(e) {
			r = e, t = void 0, n = void 0;
		}
	};
}
var Mt = (e) => async (t, n, r) => {
	let i = r ? {
		...r,
		async: !0
	} : { async: !0 }, a = t._zod.run({
		value: n,
		issues: []
	}, i);
	return a instanceof Promise && (a = await a), a.issues.length ? jt(e, a.issues, i) : {
		success: !0,
		data: a.value
	};
}, Nt = /* @__PURE__ */ Symbol.for("zod.compile.invalid"), Pt = /* @__PURE__ */ Symbol.for("zod.compile.fallback"), Ft = ((e, t, n) => {
	let r = e._zod.bag.validator;
	if (r !== void 0) {
		if (r(t) !== Nt) return !0;
		if (r.definite === !0 && n === void 0) return !1;
	}
	return It(e, t, n);
});
function It(e, t, n) {
	let r = n ? {
		...n,
		async: !1,
		abortEarly: !0
	} : {
		async: !1,
		abortEarly: !0
	}, i = e._zod.bag.fallbackRun, a;
	if (i ? (r[Pt] = !0, a = i({
		value: t,
		issues: []
	}, r)) : a = e._zod.run({
		value: t,
		issues: []
	}, r), a instanceof Promise) throw new P();
	return a.issues.length === 0;
}
var Lt = async (e, t, n) => {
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
}, Rt = (e) => {
	let t = Ot(e), n = (e, r, i, a) => {
		let o = i ? {
			...i,
			direction: "backward"
		} : { direction: "backward" };
		return t(e, r, o, Dt(n, a));
	};
	return n;
}, zt = (e) => {
	let t = Ot(e), n = (e, r, i, a) => t(e, r, i, Dt(n, a));
	return n;
}, Bt = (e) => {
	let t = kt(e), n = async (e, r, i, a) => {
		let o = i ? {
			...i,
			direction: "backward"
		} : { direction: "backward" };
		return await t(e, r, o, Dt(n, a));
	};
	return n;
}, Vt = (e) => {
	let t = kt(e), n = async (e, r, i, a) => await t(e, r, i, Dt(n, a));
	return n;
}, Ht = (e) => (t, n, r) => {
	let i = r ? {
		...r,
		direction: "backward"
	} : { direction: "backward" };
	return At(e)(t, n, i);
}, Ut = (e) => (t, n, r) => At(e)(t, n, r), Wt = (e) => async (t, n, r) => {
	let i = r ? {
		...r,
		direction: "backward"
	} : { direction: "backward" };
	return Mt(e)(t, n, i);
}, Gt = (e) => async (t, n, r) => Mt(e)(t, n, r), Kt = /^[cC][0-9a-z]{6,}$/, qt = /^[0-9a-z]+$/, Jt = /^[0-7][0-9A-HJKMNP-TV-Za-hjkmnp-tv-z]{25}$/, Yt = /^[0-9a-vA-V]{20}$/, Xt = /^[A-Za-z0-9]{27}$/, Zt = /^[a-zA-Z0-9_-]{21}$/;
function Qt(e) {
	return RegExp(`^[a-zA-Z0-9_-]{${e}}$`);
}
var $t = /^P(?:(\d+W)|(?!.*W)(?=\d|T\d)(\d+Y)?(\d+M)?(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+([.,]\d+)?S)?)?)$/, en = /^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$/, tn = (e) => e ? RegExp(`^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-${e}[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12})$`) : /^([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}|00000000-0000-0000-0000-000000000000|ffffffff-ffff-ffff-ffff-ffffffffffff)$/, nn = /^(?:[A-Za-z0-9_'+\-]+\.)*[A-Za-z0-9_'+\-]*[A-Za-z0-9_+-]@(?:[A-Za-z0-9][A-Za-z0-9\-]*\.)+[A-Za-z]{2,}$/, rn = "^(?=[\\s\\S]*[\\p{Extended_Pictographic}\\p{Regional_Indicator}\\u20E3])[\\p{Extended_Pictographic}\\p{Emoji_Component}]+$";
function an() {
	return new RegExp(rn, "u");
}
var on = /^(?:(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\.){3}(?:25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])$/, sn = /^(([0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|[0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|:((:[0-9a-fA-F]{1,4}){1,7}|:))$/, cn = /^((25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1[0-9][0-9]|[1-9][0-9]|[0-9])\/([0-9]|[1-2][0-9]|3[0-2])$/, ln = /^(([0-9a-fA-F]{1,4}:){7}[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,7}:|([0-9a-fA-F]{1,4}:){1,6}:[0-9a-fA-F]{1,4}|([0-9a-fA-F]{1,4}:){1,5}(:[0-9a-fA-F]{1,4}){1,2}|([0-9a-fA-F]{1,4}:){1,4}(:[0-9a-fA-F]{1,4}){1,3}|([0-9a-fA-F]{1,4}:){1,3}(:[0-9a-fA-F]{1,4}){1,4}|([0-9a-fA-F]{1,4}:){1,2}(:[0-9a-fA-F]{1,4}){1,5}|[0-9a-fA-F]{1,4}:((:[0-9a-fA-F]{1,4}){1,6})|:((:[0-9a-fA-F]{1,4}){1,7}|:))\/(12[0-8]|1[01][0-9]|[1-9]?[0-9])$/, un = /^$|^(?:[0-9a-zA-Z+/]{4})*(?:(?:[0-9a-zA-Z+/]{2}==)|(?:[0-9a-zA-Z+/]{3}=))?$/, dn = /^(?:[A-Za-z0-9_-]{4})*(?:[A-Za-z0-9_-]{2,3})?$/, fn = /^https?$/, pn = /^\+[1-9]\d{6,14}$/, mn = "(?:(?:\\d\\d[2468][048]|\\d\\d[13579][26]|\\d\\d0[48]|[02468][048]00|[13579][26]00)-02-29|\\d{4}-(?:(?:0[13578]|1[02])-(?:0[1-9]|[12]\\d|3[01])|(?:0[469]|11)-(?:0[1-9]|[12]\\d|30)|(?:02)-(?:0[1-9]|1\\d|2[0-8])))";
function hn(e) {
	return RegExp(`^${e}$`);
}
var gn = /*@__PURE__*/ hn(mn);
function _n(e) {
	let t = "(?:[01]\\d|2[0-3]):[0-5]\\d";
	return typeof e.precision == "number" ? e.precision === -1 ? `${t}` : e.precision === 0 ? `${t}:[0-5]\\d` : `${t}:[0-5]\\d\\.\\d{${e.precision}}` : e.seconds ? `${t}:[0-5]\\d(?:\\.\\d+)?` : `${t}(?::[0-5]\\d(?:\\.\\d+)?)?`;
}
function vn(e) {
	return RegExp(`^${_n(e)}$`);
}
function yn(e) {
	let t = ["Z"];
	e.offset && t.push("([+-](?:[01]\\d|2[0-3]):[0-5]\\d)");
	let n = `${_n({
		precision: e.precision,
		seconds: !0
	})}(?:${t.join("|")})`, r = e.local ? `${n}|${_n({ precision: e.precision })}` : n;
	return RegExp(`^${mn}T(?:${r})$`);
}
var bn = /^[\s\S]{0,}$/, xn = /^-?\d+(?:\.\d+)?$/, Sn = /^(?:true|false)$/i, Cn = /^[^A-Z]*$/, wn = /^[^a-z]*$/, L = /*@__PURE__*/ N("$ZodCheck", (e, t) => {
	var n;
	e._zod ??= {}, e._zod.def = t, (n = e._zod).onattach ?? (n.onattach = []);
}), Tn = (e) => {
	let t = e.value;
	return !he(t) && t.length !== void 0;
}, En = {
	number: "number",
	bigint: "bigint",
	object: "date"
}, Dn = /*@__PURE__*/ N("$ZodCheckLessThan", (e, t) => {
	L.init(e, t);
	let n = En[typeof t.value];
	e._zod.check = (r) => {
		(t.inclusive ? r.value <= t.value : r.value < t.value) || r.issues.push({
			origin: En[typeof r.value] ?? n,
			code: "too_big",
			maximum: typeof t.value == "object" ? t.value.getTime() : t.value,
			input: r.value,
			inclusive: t.inclusive,
			inst: e,
			continue: !t.abort
		});
	};
}), On = /*@__PURE__*/ N("$ZodCheckGreaterThan", (e, t) => {
	L.init(e, t);
	let n = En[typeof t.value];
	e._zod.check = (r) => {
		(t.inclusive ? r.value >= t.value : r.value > t.value) || r.issues.push({
			origin: En[typeof r.value] ?? n,
			code: "too_small",
			minimum: typeof t.value == "object" ? t.value.getTime() : t.value,
			input: r.value,
			inclusive: t.inclusive,
			inst: e,
			continue: !t.abort
		});
	};
}), kn = /*@__PURE__*/ N("$ZodCheckMultipleOf", (e, t) => {
	L.init(e, t), e._zod.check = (n) => {
		if (typeof n.value != typeof t.value) throw Error("Cannot mix number and bigint in multiple_of check.");
		(typeof n.value == "bigint" ? t.value !== BigInt(0) && n.value % t.value === BigInt(0) : _e(n.value, t.value) === 0) || n.issues.push({
			origin: typeof n.value,
			code: "not_multiple_of",
			divisor: t.value,
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), An = /*@__PURE__*/ N("$ZodCheckNumberFormat", (e, t) => {
	L.init(e, t), t.format = t.format || "float64";
	let n = t.format?.includes("int"), r = n ? "int" : "number", [i, a] = Pe[t.format];
	e._zod.check = (o) => {
		let s = o.value;
		if (n) {
			if (!Number.isInteger(s)) {
				o.issues.push({
					expected: r,
					format: t.format,
					code: "invalid_type",
					continue: !1,
					input: s,
					inst: e
				});
				return;
			}
			if (!Number.isSafeInteger(s)) {
				s > 0 ? o.issues.push({
					input: s,
					code: "too_big",
					maximum: 2 ** 53 - 1,
					note: "Integers must be within the safe integer range.",
					inst: e,
					origin: r,
					inclusive: !0,
					continue: !t.abort
				}) : o.issues.push({
					input: s,
					code: "too_small",
					minimum: -(2 ** 53 - 1),
					note: "Integers must be within the safe integer range.",
					inst: e,
					origin: r,
					inclusive: !0,
					continue: !t.abort
				});
				return;
			}
		}
		s < i && o.issues.push({
			origin: "number",
			input: s,
			code: "too_small",
			minimum: i,
			inclusive: !0,
			inst: e,
			continue: !t.abort
		}), s > a && o.issues.push({
			origin: "number",
			input: s,
			code: "too_big",
			maximum: a,
			inclusive: !0,
			inst: e,
			continue: !t.abort
		});
	};
}), jn = /*@__PURE__*/ N("$ZodCheckMaxLength", (e, t) => {
	var n;
	L.init(e, t), (n = e._zod.def).when ?? (n.when = Tn), e._zod.check = (n) => {
		let r = n.value, i = r.length;
		if ((typeof r == "string" && i > t.maximum ? Qe(r) : i) <= t.maximum) return;
		let a = $e(r);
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
}), Mn = /*@__PURE__*/ N("$ZodCheckMinLength", (e, t) => {
	var n;
	L.init(e, t), (n = e._zod.def).when ?? (n.when = Tn), e._zod.check = (n) => {
		let r = n.value, i = r.length;
		if ((typeof r == "string" && i >= t.minimum && i < t.minimum * 2 ? Qe(r) : i) >= t.minimum) return;
		let a = $e(r);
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
}), Nn = /*@__PURE__*/ N("$ZodCheckLengthEquals", (e, t) => {
	var n;
	L.init(e, t), (n = e._zod.def).when ?? (n.when = Tn), e._zod.check = (n) => {
		let r = n.value, i = r.length, a = typeof r == "string" && i >= t.length && i <= t.length * 2 ? Qe(r) : i;
		if (a === t.length) return;
		let o = $e(r), s = a > t.length;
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
}), Pn = /*@__PURE__*/ N("$ZodCheckStringFormat", (e, t) => {
	var n, r;
	L.init(e, t), t.pattern ? (n = e._zod).check ?? (n.check = (n) => {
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
}), Fn = /*@__PURE__*/ N("$ZodCheckRegex", (e, t) => {
	Pn.init(e, t), e._zod.check = (n) => {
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
}), In = /*@__PURE__*/ N("$ZodCheckLowerCase", (e, t) => {
	t.pattern ??= Cn, Pn.init(e, t);
}), Ln = /*@__PURE__*/ N("$ZodCheckUpperCase", (e, t) => {
	t.pattern ??= wn, Pn.init(e, t);
}), Rn = /*@__PURE__*/ N("$ZodCheckIncludes", (e, t) => {
	L.init(e, t);
	let n = je(t.includes);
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
}), zn = /*@__PURE__*/ N("$ZodCheckStartsWith", (e, t) => {
	L.init(e, t);
	let n = RegExp(`^${je(t.prefix)}.*`);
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
}), Bn = /*@__PURE__*/ N("$ZodCheckEndsWith", (e, t) => {
	L.init(e, t);
	let n = RegExp(`.*${je(t.suffix)}$`);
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
}), Vn = /*@__PURE__*/ N("$ZodCheckOverwrite", (e, t) => {
	L.init(e, t), e._zod.check = (e) => {
		e.value = t.tx(e.value);
	};
}), Hn = class {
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
}, Un = {
	major: 4,
	minor: 6,
	patch: 7
}, R = /*@__PURE__*/ N("$ZodType", (e, t) => {
	var n;
	e ??= {}, e._zod.def = t, e._zod.bag = e._zod.bag || {}, e._zod.version = Un;
	let r = e._zod.def.checks, i = e._zod.traits.has("$ZodCheck") ? [e, ...r ?? []] : r?.length ? [...r] : [];
	for (let t of i) for (let n of t._zod.onattach) n(e);
	if (i.length === 0) (n = e._zod).deferred ?? (n.deferred = []), e._zod.deferred?.push(() => {
		e._zod.run = e._zod.parse;
	});
	else {
		let t = (t, n, r) => {
			if (t.memo) return t;
			let i = A(t), a;
			for (let o of n) {
				if (o._zod.def.when) {
					if (Ge(t) || !o._zod.def.when(t)) continue;
				} else if (i) continue;
				let n = t.issues.length, s = o._zod.check(t);
				if (s instanceof Promise && r?.async === !1) throw new P();
				if (a || s instanceof Promise) a = (a ?? Promise.resolve()).then(async () => {
					await s, t.issues.length !== n && (Ye(t.issues, n, e), i ||= A(t, n));
				});
				else {
					if (t.issues.length === n) continue;
					Ye(t.issues, n, e), i ||= A(t, n);
				}
			}
			return a ? a.then(() => t) : t;
		}, n = (n, r, a) => {
			if (A(n)) return n.aborted = !0, n;
			let o = t(r, i, a);
			if (o instanceof Promise) {
				if (a.async === !1) throw new P();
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
				if (a.async === !1) throw new P();
				return o.then((e) => t(e, i, a));
			}
			return t(o, i, a);
		};
	}
}, {
	get "~standard"() {
		return rt(this, "~standard", Kn(this));
	},
	set "~standard"(e) {
		j(this, "~standard", e);
	}
}), Wn = (e, t) => e.issues.length ? { issues: e.issues.map((e) => Xe(e, t, I())) } : { value: e.value };
async function Gn(e, t) {
	let n = { async: !0 };
	return Wn(await e._zod.run({
		value: t,
		issues: []
	}, n), n);
}
function Kn(e) {
	return {
		validate: (t) => {
			let n = { async: !1 };
			try {
				let r = e._zod.run({
					value: t,
					issues: []
				}, n);
				if (!(r instanceof Promise)) return Wn(r, n);
			} catch {}
			return Gn(e, t);
		},
		vendor: "zod",
		version: 1
	};
}
var qn = /*@__PURE__*/ N("$ZodString", (e, t) => {
	R.init(e, t), e._zod.pattern = t.pattern ?? bn, e._zod.parse = (n, r) => {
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
}), z = /*@__PURE__*/ N("$ZodStringFormat", (e, t) => {
	Pn.init(e, t), qn.init(e, t);
}), Jn = /*@__PURE__*/ N("$ZodGUID", (e, t) => {
	t.pattern ??= en, z.init(e, t);
}), Yn = /*@__PURE__*/ N("$ZodUUID", (e, t) => {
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
		t.pattern ??= tn(e);
	} else t.pattern ??= tn();
	z.init(e, t);
}), Xn = /*@__PURE__*/ N("$ZodEmail", (e, t) => {
	t.pattern ??= nn, z.init(e, t);
});
function Zn(e) {
	try {
		return typeof URL < "u" && typeof URL.canParse == "function" ? URL.canParse(e) : (new URL(e), !0);
	} catch {
		return !1;
	}
}
function Qn(e, t) {
	return !("normalize" in t) && !("hostname" in t) && !("protocol" in t) ? Zn(e) || 2 : $n(e, t);
}
function $n(e, t) {
	if (!t.normalize && t.protocol?.source === fn.source && !/^https?:\/\//i.test(e)) return 1;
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
var er = /[\t\n\r]/g;
function tr(e) {
	return e.replace(er, "");
}
function nr(e, t) {
	return t.lastIndex = 0, t.test(e.hostname);
}
function rr(e, t) {
	return t.lastIndex = 0, t.test(e.protocol.endsWith(":") ? e.protocol.slice(0, -1) : e.protocol);
}
var ir = /*@__PURE__*/ N("$ZodURL", (e, t) => {
	z.init(e, t), e._zod.check = (n) => {
		try {
			let r = n.value.trim(), i = Qn(r, t);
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
				n.value = tr(r);
				return;
			}
			t.hostname && !nr(i, t.hostname) && n.issues.push({
				code: "invalid_format",
				format: "url",
				note: "Invalid hostname",
				pattern: t.hostname.source,
				input: n.value,
				inst: e,
				continue: !t.abort
			}), t.protocol && !rr(i, t.protocol) && n.issues.push({
				code: "invalid_format",
				format: "url",
				note: "Invalid protocol",
				pattern: t.protocol.source,
				input: n.value,
				inst: e,
				continue: !t.abort
			}), n.value = t.normalize ? i.href : tr(r);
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
}), ar = /*@__PURE__*/ N("$ZodEmoji", (e, t) => {
	t.pattern ??= an(), z.init(e, t);
}), or = /*@__PURE__*/ N("$ZodNanoID", (e, t) => {
	if (t.length !== void 0 && (!Number.isInteger(t.length) || t.length < 1)) throw Error(`Invalid nanoid length: ${t.length}`);
	t.pattern ??= t.length === void 0 ? Zt : Qt(t.length), z.init(e, t);
}), sr = /*@__PURE__*/ N("$ZodCUID", (e, t) => {
	t.pattern ??= Kt, z.init(e, t);
}), cr = /*@__PURE__*/ N("$ZodCUID2", (e, t) => {
	t.pattern ??= qt, z.init(e, t);
}), lr = /*@__PURE__*/ N("$ZodULID", (e, t) => {
	t.pattern ??= Jt, z.init(e, t);
}), ur = /*@__PURE__*/ N("$ZodXID", (e, t) => {
	t.pattern ??= Yt, z.init(e, t);
}), dr = /*@__PURE__*/ N("$ZodKSUID", (e, t) => {
	t.pattern ??= Xt, z.init(e, t);
}), fr = /*@__PURE__*/ N("$ZodISODateTime", (e, t) => {
	t.pattern ??= yn(t), z.init(e, t);
}), pr = /*@__PURE__*/ N("$ZodISODate", (e, t) => {
	t.pattern ??= gn, z.init(e, t);
}), mr = /*@__PURE__*/ N("$ZodISOTime", (e, t) => {
	t.pattern ??= vn(t), z.init(e, t);
}), hr = /*@__PURE__*/ N("$ZodISODuration", (e, t) => {
	t.pattern ??= $t, z.init(e, t);
}), gr = /*@__PURE__*/ N("$ZodIPv4", (e, t) => {
	t.pattern ??= on, z.init(e, t);
}), _r = /^[0-9a-fA-F:.]+$/;
function vr(e) {
	return _r.test(e) ? Zn(`http://[${e}]`) : !1;
}
var yr = /*@__PURE__*/ N("$ZodIPv6", (e, t) => {
	t.pattern ??= sn, z.init(e, t), e._zod.check = (n) => {
		vr(n.value) || n.issues.push({
			code: "invalid_format",
			format: "ipv6",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), br = /*@__PURE__*/ N("$ZodCIDRv4", (e, t) => {
	t.pattern ??= cn, z.init(e, t);
});
function xr(e) {
	let t = e.split("/");
	if (t.length !== 2) return !1;
	let [n, r] = t;
	if (!r) return !1;
	let i = Number(r);
	return `${i}` !== r || i < 0 || i > 128 ? !1 : vr(n);
}
var Sr = /*@__PURE__*/ N("$ZodCIDRv6", (e, t) => {
	t.pattern ??= ln, z.init(e, t), e._zod.check = (n) => {
		xr(n.value) || n.issues.push({
			code: "invalid_format",
			format: "cidrv6",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
});
function Cr(e) {
	if (e === "") return !0;
	if (/\s/.test(e) || e.length % 4 != 0) return !1;
	try {
		return atob(e), !0;
	} catch {
		return !1;
	}
}
var wr = /^[0-9a-zA-Z+/]*={0,2}$/, Tr = /*@__PURE__*/ N("$ZodBase64", (e, t) => {
	t.pattern ??= wr, z.init(e, t), e._zod.check = (n) => {
		Cr(n.value) || n.issues.push({
			code: "invalid_format",
			format: "base64",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), Er = /^[A-Za-z0-9_-]*$/;
function Dr(e) {
	if (!Er.test(e)) return !1;
	let t = e.replace(/[-_]/g, (e) => e === "-" ? "+" : "/");
	return Cr(t.padEnd(Math.ceil(t.length / 4) * 4, "="));
}
var Or = /*@__PURE__*/ N("$ZodBase64URL", (e, t) => {
	t.pattern ??= Er, z.init(e, t), e._zod.check = (n) => {
		Dr(n.value) || n.issues.push({
			code: "invalid_format",
			format: "base64url",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), kr = /*@__PURE__*/ N("$ZodE164", (e, t) => {
	t.pattern ??= pn, z.init(e, t);
});
function Ar(e, t = null) {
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
var jr = /*@__PURE__*/ N("$ZodJWT", (e, t) => {
	z.init(e, t), e._zod.check = (n) => {
		Ar(n.value, t.alg) || n.issues.push({
			code: "invalid_format",
			format: "jwt",
			input: n.value,
			inst: e,
			continue: !t.abort
		});
	};
}), Mr = /*@__PURE__*/ N("$ZodNumber", (e, t) => {
	R.init(e, t), e._zod.pattern = xn, e._zod.parse = (n, r) => {
		if (t.coerce) try {
			n.value = Number(n.value);
		} catch {}
		let i = n.value;
		if (typeof i == "number" && !Number.isNaN(i) && Number.isFinite(i)) return n;
		let a = typeof i == "number" ? Number.isNaN(i) ? "NaN" : Number.isFinite(i) ? void 0 : String(i) : void 0;
		return n.issues.push({
			expected: "number",
			code: "invalid_type",
			input: i,
			inst: e,
			...a ? { received: a } : {}
		}), n;
	};
}), Nr = /*@__PURE__*/ N("$ZodNumberFormat", (e, t) => {
	An.init(e, t), Mr.init(e, t);
}), Pr = /*@__PURE__*/ N("$ZodBoolean", (e, t) => {
	R.init(e, t), e._zod.pattern = Sn, e._zod.parse = (n, r) => {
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
}), Fr = /*@__PURE__*/ N("$ZodUnknown", (e, t) => {
	R.init(e, t), e._zod.parse = (e) => e;
}), Ir = /*@__PURE__*/ N("$ZodNever", (e, t) => {
	R.init(e, t), e._zod.parse = (t, n) => (t.issues.push({
		expected: "never",
		code: "invalid_type",
		input: t.value,
		inst: e
	}), t);
});
function Lr(e, t) {
	let n = Je(e._zod.def.checks);
	if (!n.length) return;
	let r = Math.min(...n.map((e) => e[0])), i = e._zod.parse;
	e._zod.parse = (n, a) => {
		let o = t(n.value);
		if (o > r && !a?.skipChecks && a?.direction !== "backward") {
			for (let [t, r] of Je(e._zod.def.checks)) if (o > t && r._zod.def.when(n)) {
				let t = n.issues.length;
				return r._zod.check(n), n.issues[t].continue = !1, Ye(n.issues, t, e), n;
			}
		}
		return i(n, a);
	};
}
var Rr = (e) => Array.isArray(e) ? e.length : -1;
function zr(e, t, n) {
	e.issues.length && t.issues.push(...Ke(n, e.issues)), t.value[n] = e.value;
}
var Br = /*@__PURE__*/ N("$ZodArray", (e, t) => {
	R.init(e, t);
	let n = F.memoizer;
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
			if (c instanceof Promise) o.push(c.then((t) => zr(t, r, e)));
			else if (zr(c, r, e), s && c.issues.length !== 0 && A(c)) break;
		}
		return o.length ? Promise.all(o).then(() => r) : r;
	}, Lr(e, Rr);
});
function Vr(e, t, n, r, i, a) {
	let o = n in r, s = a === "optional";
	if (o || !s || i !== "optional") {
		if (e.issues.length) {
			if (i !== void 0 && s && !o) return;
			t.issues.push(...Ke(n, e.issues));
		}
		!o && i === void 0 ? e.issues.length || t.issues.push({
			code: "invalid_type",
			expected: "nonoptional",
			input: void 0,
			path: [n]
		}) : e.value === void 0 ? (o || i === "defaulted" && !s) && (t.value[n] = void 0) : t.value[n] = e.value;
	}
}
var Hr = [];
function Ur(e) {
	let t = Object.keys(e.shape), n = Object.getOwnPropertySymbols(e.shape), r = n.length ? n : Hr, i = r.length ? [...t, ...r] : t;
	for (let t of i) if (!e.shape?.[t]?._zod?.traits?.has("$ZodType")) throw Error(`Invalid element at key "${String(t)}": expected a Zod schema`);
	let a = Ne(e.shape);
	return {
		...e,
		allKeys: i,
		symbolKeys: r,
		keySet: new Set(t),
		numKeys: t.length,
		optionalKeys: new Set(a)
	};
}
function Wr(e, t, n, r, i, a, o) {
	let s = [], c = i.keySet, l = i.catchall._zod, u = l.def.type, d = l.optin, f = l.optout, p = 0;
	for (let i in t) {
		if (o && n.issues.length !== p) {
			if (A(n, p)) break;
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
		a instanceof Promise ? e.push(a.then((e) => Vr(e, n, i, t, d, f))) : Vr(a, n, i, t, d, f);
	}
	return s.length && n.issues.push({
		code: "unrecognized_keys",
		keys: s,
		input: t,
		inst: a,
		continue: !0
	}), e.length ? Promise.all(e).then(() => n) : n;
}
var Gr = /*@__PURE__*/ N("$ZodObject", (e, t) => {
	R.init(e, t);
	let n = Object.getOwnPropertyDescriptor(t, "shape"), r = n?.get ? n.get.raw : t.shape ?? {};
	if (r) {
		let e = () => {
			let n = { ...r };
			return Object.defineProperty(t, "shape", { value: n }), e.raw = n, n;
		};
		e.raw = r, Object.defineProperty(t, "shape", { get: e });
	}
	let i = me(() => Ur(t));
	M(e, "propValues", (e) => {
		let t = e.def.shape, n = {};
		for (let e in t) {
			let r = t[e]._zod;
			if (r.values) {
				Object.prototype.hasOwnProperty.call(n, e) || ve(n, e, /* @__PURE__ */ new Set());
				for (let t of r.values) n[e].add(t);
				r.optin !== void 0 && n[e].add(void 0);
			}
		}
		return n;
	});
	let a = Ee, o = t.catchall, s, c = F.memoizer;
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
				if (A(t, f)) break;
				f = t.issues.length;
			}
			if (e === "__proto__") continue;
			let i = u[e], a = i._zod.optin, o = i._zod.optout, s = i._zod.run({
				value: r[e],
				issues: []
			}, n);
			s instanceof Promise ? l.push(s.then((n) => Vr(n, t, e, r, a, o))) : Vr(s, t, e, r, a, o);
		}
		return o ? Wr(l, r, t, n, i.value, e, d === !0) : l.length ? Promise.all(l).then(() => t) : t;
	};
}), Kr = /*@__PURE__*/ N("$ZodObjectJIT", (e, t) => {
	Gr.init(e, t);
	let n = e._zod.parse, r = me(() => Ur(t)), i = F.memoizer, a = (t) => {
		let n = r.value, a = n.symbolKeys, o = new Hn(["payload", "ctx"], {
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
			let n = l[e], r = typeof e == "symbol" ? `syms[${a.indexOf(e)}]` : Ce(e), i = `${r} in input`, u = t[e], d = u?._zod?.optin, f = d !== void 0, p = u?._zod?.optout === "optional";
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
	}, o, s = Ee, c = !F.jitless, l = c && De.value, u = t.catchall, d;
	e._zod.parse = (i, f) => {
		d ??= r.value;
		let p = i.value;
		return s(p) ? c && l && f?.async === !1 && f.jitless !== !0 ? (o ||= a(t.shape), i = o(i, f), u ? Wr([], p, i, f, d, e, f?.abortEarly === !0) : i) : n(i, f) : (i.issues.push({
			expected: "object",
			code: "invalid_type",
			input: p,
			inst: e
		}), i);
	};
});
function qr(e, t, n, r) {
	for (let n of e) if (n.issues.length === 0) return t.value = n.value, t;
	let i = e.filter((e) => !A(e));
	return i.length === 1 ? (t.value = i[0].value, i[0]) : (t.issues.push({
		code: "invalid_union",
		input: t.value,
		inst: n,
		errors: e.map((e) => e.issues.map((e) => Xe(e, r, I())))
	}), t);
}
var Jr = /*@__PURE__*/ N("$ZodUnion", (e, t) => {
	R.init(e, t), M(e, "optin", (e) => e.def.options.some((e) => e._zod.optin === "defaulted") ? "defaulted" : e.def.options.some((e) => e._zod.optin !== void 0) ? "optional" : void 0), M(e, "optout", (e) => e.def.options.some((e) => e._zod.optout === "optional") ? "optional" : void 0), M(e, "values", (e) => {
		if (e.def.options.every((e) => e._zod.values)) return new Set(e.def.options.flatMap((e) => Array.from(e._zod.values)));
	}), M(e, "pattern", (e) => {
		if (e.def.options.every((e) => e._zod.pattern)) {
			let t = e.def.options.map((e) => e._zod.pattern);
			return RegExp(`^(${t.map((e) => ge(e.source)).join("|")})$`);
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
		return a ? Promise.all(o).then((t) => qr(t, r, e, i)) : qr(o, r, e, i);
	};
}), Yr = /*@__PURE__*/ N("$ZodIntersection", (e, t) => {
	R.init(e, t), e._zod.parse = (e, n) => {
		let r = e.value, i = t.left._zod.run({
			value: r,
			issues: []
		}, n), a = t.right._zod.run({
			value: r,
			issues: []
		}, n);
		return i instanceof Promise || a instanceof Promise ? Promise.all([i, a]).then(([t, n]) => Zr(e, t, n)) : Zr(e, i, a);
	};
});
function Xr(e, t) {
	if (e === t || e instanceof Date && t instanceof Date && +e == +t) return {
		valid: !0,
		data: e
	};
	if (Oe(e) && Oe(t)) {
		let n = Object.keys(t), r = Object.keys(e).filter((e) => n.indexOf(e) !== -1), i = {
			...e,
			...t
		};
		Object.prototype.hasOwnProperty.call(i, "__proto__") && delete i.__proto__;
		for (let n of r) {
			if (n === "__proto__") continue;
			let r = Xr(e[n], t[n]);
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
			let i = Xr(e[r], t[r]);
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
function Zr(e, t, n) {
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
	let c = Xr(t.value, n.value);
	if (!c.valid) {
		if (A(e)) return e;
		throw Error(`Unmergable intersection. Error path: ${JSON.stringify(c.mergeErrorPath)}`);
	}
	return e.value = c.data, e;
}
var Qr = /*@__PURE__*/ N("$ZodEnum", (e, t) => {
	R.init(e, t);
	let n = de(t.entries), r = new Set(n);
	e._zod.values = r, M(e, "pattern", (e) => {
		let t = de(e.def.entries).filter((e) => Ae.has(typeof e));
		return RegExp(t.length ? `^(${t.map((e) => je(e.toString())).join("|")})$` : "^[^\\s\\S]$");
	}), e._zod.parse = (t, i) => {
		let a = t.value;
		return r.has(a) || t.issues.push({
			code: "invalid_value",
			values: n,
			input: a,
			inst: e
		}), t;
	};
}), $r = /*@__PURE__*/ N("$ZodLiteral", (e, t) => {
	R.init(e, t);
	let n = new Set(t.values);
	e._zod.values = n, M(e, "pattern", (e) => {
		let t = e.def.values;
		return RegExp(t.length ? `^(${t.map((e) => typeof e == "string" ? je(e) : e ? je(e.toString()) : String(e)).join("|")})$` : "^[^\\s\\S]$");
	}), e._zod.parse = (r, i) => {
		let a = r.value;
		return n.has(a) || r.issues.push({
			code: "invalid_value",
			values: t.values,
			input: a,
			inst: e
		}), r;
	};
}), ei = /*@__PURE__*/ N("$ZodTransform", (e, t) => {
	R.init(e, t), e._zod.optin = "optional", F.memoizer?.guard(e), e._zod.parse = (n, r) => {
		if (r.direction === "backward") throw new _t(e.constructor.name);
		let i = t.transform(n.value, n);
		if (r.async) return (i instanceof Promise ? i : Promise.resolve(i)).then((e) => (n.value = e, n));
		if (i instanceof Promise) throw new P();
		return n.value = i, n;
	};
});
function ti(e, t) {
	return e.value = t.issues.length ? void 0 : t.value, e;
}
var ni = /*@__PURE__*/ N("$ZodOptional", (e, t) => {
	R.init(e, t), M(e, "optin", (e) => e.def.innerType._zod.optin === "defaulted" ? "defaulted" : "optional"), e._zod.optout = "optional", M(e, "values", (e) => {
		let t = e.def.innerType._zod.values;
		return t ? /* @__PURE__ */ new Set([...t, void 0]) : void 0;
	}), M(e, "pattern", (e) => {
		let t = e.def.innerType._zod.pattern;
		return t ? RegExp(`^(${ge(t.source)})?$`) : void 0;
	}), e._zod.parse = (e, n) => {
		if (e.value === void 0) {
			if (t.innerType._zod.optin !== "defaulted") return e;
			let r = t.innerType._zod.run({
				value: e.value,
				issues: []
			}, n);
			return r instanceof Promise ? r.then((t) => ti(e, t)) : ti(e, r);
		}
		return t.innerType._zod.run(e, n);
	};
}), ri = /*@__PURE__*/ N("$ZodExactOptional", (e, t) => {
	ni.init(e, t), M(e, "values", (e) => e.def.innerType._zod.values), M(e, "pattern", (e) => e.def.innerType._zod.pattern), e._zod.parse = (e, n) => t.innerType._zod.run(e, n);
}), ii = /*@__PURE__*/ N("$ZodNullable", (e, t) => {
	R.init(e, t), M(e, "optin", (e) => e.def.innerType._zod.optin), M(e, "optout", (e) => e.def.innerType._zod.optout), M(e, "pattern", (e) => {
		let t = e.def.innerType._zod.pattern;
		return t ? RegExp(`^(${ge(t.source)}|null)$`) : void 0;
	}), M(e, "values", (e) => e.def.innerType._zod.values ? /* @__PURE__ */ new Set([...e.def.innerType._zod.values, null]) : void 0), e._zod.parse = (e, n) => e.value === null ? e : t.innerType._zod.run(e, n);
}), ai = /*@__PURE__*/ N("$ZodDefault", (e, t) => {
	R.init(e, t), e._zod.optin = "defaulted", M(e, "values", (e) => e.def.innerType._zod.values), e._zod.parse = (e, n) => {
		if (n.direction === "backward") return t.innerType._zod.run(e, n);
		if (e.value === void 0) return e.value = t.defaultValue, e;
		let r = t.innerType._zod.run(e, n);
		return r instanceof Promise ? r.then((e) => oi(e, t)) : oi(r, t);
	};
});
function oi(e, t) {
	return e.value === void 0 && (e.value = t.defaultValue), e;
}
var si = /*@__PURE__*/ N("$ZodPrefault", (e, t) => {
	R.init(e, t), e._zod.optin = "defaulted", M(e, "values", (e) => e.def.innerType._zod.values), e._zod.parse = (e, n) => (n.direction === "backward" || e.value === void 0 && (e.value = t.defaultValue), t.innerType._zod.run(e, n));
}), ci = /*@__PURE__*/ N("$ZodNonOptional", (e, t) => {
	R.init(e, t), M(e, "values", (e) => {
		let t = e.def.innerType._zod.values;
		return t ? new Set([...t].filter((e) => e !== void 0)) : void 0;
	}), e._zod.parse = (n, r) => {
		let i = t.innerType._zod.run(n, r);
		return i instanceof Promise ? i.then((t) => li(t, e)) : li(i, e);
	};
});
function li(e, t) {
	return !e.issues.length && e.value === void 0 && e.issues.push({
		code: "invalid_type",
		expected: "nonoptional",
		input: e.value,
		inst: t
	}), e;
}
function ui(e, t, n, r) {
	return t.issues.length ? (e.value = n.catchValue({
		...t,
		value: e.value,
		error: { issues: t.issues.map((e) => Xe(e, r, I())) },
		input: e.value
	}), e) : (e.value = t.value, t.memo && (e.memo = !0), e);
}
var di = /*@__PURE__*/ N("$ZodCatch", (e, t) => {
	R.init(e, t), M(e, "optin", (e) => e.def.innerType._zod.optin === "defaulted" ? "defaulted" : "optional"), M(e, "optout", (e) => e.def.innerType._zod.optout), M(e, "values", (e) => e.def.innerType._zod.values), e._zod.parse = (e, n) => {
		if (n.direction === "backward") return t.innerType._zod.run(e, n);
		let r = t.innerType._zod.run({
			value: e.value,
			issues: []
		}, n);
		return r instanceof Promise ? r.then((r) => ui(e, r, t, n)) : ui(e, r, t, n);
	};
}), fi = /*@__PURE__*/ N("$ZodPipe", (e, t) => {
	R.init(e, t), M(e, "values", (e) => e.def.in._zod.values), M(e, "optin", (e) => e.def.in._zod.optin), M(e, "optout", (e) => e.def.out._zod.optout), M(e, "propValues", (e) => e.def.in._zod.propValues), e._zod.parse = (e, n) => {
		if (n.direction === "backward") {
			let r = t.out._zod.run(e, n);
			return r instanceof Promise ? r.then((e) => pi(e, t.in, n)) : pi(r, t.in, n);
		}
		let r = t.in._zod.run(e, n);
		return r instanceof Promise ? r.then((e) => pi(e, t.out, n)) : pi(r, t.out, n);
	};
});
function pi(e, t, n) {
	return e.issues.some((e) => e.code !== "unrecognized_keys") ? (e.aborted = !0, e) : t._zod.run({
		value: e.value,
		issues: e.issues
	}, n);
}
var mi = /*@__PURE__*/ N("$ZodReadonly", (e, t) => {
	R.init(e, t), M(e, "propValues", (e) => e.def.innerType._zod.propValues), M(e, "values", (e) => e.def.innerType._zod.values), M(e, "optin", (e) => e.def.innerType?._zod?.optin), M(e, "optout", (e) => e.def.innerType?._zod?.optout), e._zod.parse = (e, n) => {
		if (n.direction === "backward") return t.innerType._zod.run(e, n);
		let r = t.innerType._zod.run(e, n);
		return r instanceof Promise ? r.then(hi) : hi(r);
	};
});
function hi(e) {
	return e.memo || (e.value = Object.freeze(e.value)), e;
}
var gi = /*@__PURE__*/ N("$ZodCustom", (e, t) => {
	L.init(e, t), R.init(e, t), e._zod.parse = (e, t) => e, e._zod.check = (n) => {
		let r = n.value, i = t.fn(r);
		if (i instanceof Promise) return i.then((t) => _i(t, n, r, e));
		_i(i, n, r, e);
	};
});
function _i(e, t, n, r) {
	if (!e) {
		let e = {
			code: "custom",
			input: n,
			inst: r,
			path: [...r._zod.def.path ?? []],
			continue: !r._zod.def.abort
		};
		r._zod.def.params && (e.params = r._zod.def.params), t.issues.push(tt(e));
	}
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/memoizer.js
var vi = class extends Error {
	constructor() {
		super("Cannot parse a reference cycle that closes through a transform"), this.name = "ZodCyclicError";
	}
}, yi = "~memo", bi = [];
function xi(e) {
	return typeof e == "object" && !!e;
}
function Si(e) {
	return e.map((e) => e.path ? {
		...e,
		path: e.path.slice()
	} : { ...e });
}
var Ci = /*@__PURE__*/ new WeakMap(), wi = 0, Ti = 1, Ei = 2;
function Di(e, t, n) {
	let r = Ci.get(e);
	if (r !== void 0) return r ? Ei : wi;
	if (t.has(e)) return Ei;
	t.add(e);
	let i = wi, a = (e) => {
		if (i !== Ei && e?._zod) {
			let r = Di(e, t, n);
			r > i && (i = r);
		}
	}, o = (e, r) => {
		let i = wi;
		for (let a of Reflect.ownKeys(e)) {
			let o = Object.getOwnPropertyDescriptor(e, a);
			if (r && !o.enumerable) continue;
			let s = o.get ? Ti : o.value?._zod ? Di(o.value, t, n) : wi;
			s > i && (i = s);
		}
		return i;
	}, s = (e) => {
		e > i && (i = e);
	}, c = e._zod.def;
	switch (c.type) {
		case "object": {
			let e = ye(c);
			s(e ? o(e, !0) : Ti), a(c.catchall);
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
			s(r ? Di(r, t, !1) : Ti);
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
	return t.delete(e), Oi(e, i);
}
function Oi(e, t) {
	return t !== Ti && Ci.set(e, t === Ei), t;
}
function ki(e, t) {
	let n = e.buckets.get(t);
	return n || (n = /* @__PURE__ */ new WeakMap(), e.buckets.set(t, n)), n;
}
var Ai, ji = [], Mi = {
	alloc(e, t, n) {
		let r = Ai;
		if (!r) return n;
		Ai = void 0;
		let i = {
			value: n,
			issues: null
		};
		return r.set(t.value, i), ji.push(i), n;
	},
	guard(e) {
		var t;
		(t = e._zod).deferred ?? (t.deferred = []), e._zod.deferred.push(() => {
			let t = e._zod.parse, n = (e, n) => {
				if (n.direction !== "backward" && Pi(n, e.value)) throw new vi();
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
					let i = Di(e, /* @__PURE__ */ new Set(), !1);
					if (i === wi) return e._zod.parse = t, e._zod.run === o && (e._zod.run = t), t(s, c);
					i === Ei || r ? n = !0 : r = !0;
				}
				let l = s.value;
				if (!xi(l)) return t(s, c);
				let u = c[yi];
				u || (u = {
					buckets: /* @__PURE__ */ new WeakMap(),
					backEdges: void 0
				}, c[yi] = u);
				let d;
				i === c ? d = a : (d = ki(u, e), i = c, a = d);
				let f = d.get(l);
				if (f) return s.value = f.value, f.issues ? f.issues.length && s.issues.push(...Si(f.issues)) : (s.memo = !0, u.backEdges ?? (u.backEdges = /* @__PURE__ */ new WeakSet()), u.backEdges.add(f.value)), s;
				Ai = d;
				let p = ji.length, m = t(s, c);
				Ai = void 0;
				let h = ji.length > p ? ji.pop() : void 0;
				return m instanceof Promise ? m.then((e) => (h && (h.issues = e.issues.length ? Si(e.issues) : bi), e)) : (h && (h.issues = m.issues.length ? Si(m.issues) : bi), m);
			};
			e._zod.parse = o, e._zod.run === t && (e._zod.run = o);
		});
	}
};
function Ni() {
	return Mi;
}
function Pi(e, t) {
	let n = e[yi]?.backEdges;
	return n !== void 0 && xi(t) && n.has(t);
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/locales/en.js
var Fi = () => {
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
			case "invalid_type": return `Invalid input: expected ${i(e.expected)}, received ${i(et(e.input), e.input)}`;
			case "invalid_value": return e.values.length === 1 ? `Invalid input: expected ${Me(e.values[0])}` : `Invalid option: expected one of ${w(e.values, "|")}`;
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
			case "unrecognized_keys": return `Unrecognized key${e.keys.length > 1 ? "s" : ""}: ${w(e.keys, ", ")}`;
			case "invalid_key": return `Invalid key in ${e.origin}`;
			case "invalid_union": return e.options && Array.isArray(e.options) && e.options.length > 0 ? `Invalid discriminator value. Expected ${e.options.map((e) => `'${e}'`).join(" | ")}` : e.inclusive === !1 ? "Invalid input: more than one option matched" : "Invalid input";
			case "invalid_element": return `Invalid value in ${e.origin}`;
			default: return "Invalid input";
		}
	};
};
function Ii() {
	return { localeError: Fi() };
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/registries.js
var Li, Ri = class {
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
function zi() {
	return new Ri();
}
(Li = globalThis).__zod_globalRegistry ?? (Li.__zod_globalRegistry = zi());
var Bi = globalThis.__zod_globalRegistry;
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/api.js
function Vi(e) {
	return e.checks &&= [...e.checks], e;
}
// @__NO_SIDE_EFFECTS__
function Hi(e, t) {
	return new e(Vi({
		type: "string",
		...k(t)
	}));
}
// @__NO_SIDE_EFFECTS__
function Ui(e, t) {
	return new e({
		type: "string",
		format: "email",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Wi(e, t) {
	return new e({
		type: "string",
		format: "guid",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Gi(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Ki(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		version: "v4",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function qi(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		version: "v6",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Ji(e, t) {
	return new e({
		type: "string",
		format: "uuid",
		check: "string_format",
		abort: !1,
		version: "v7",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Yi(e, t) {
	return new e({
		type: "string",
		format: "url",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Xi(e, t) {
	return new e({
		type: "string",
		format: "emoji",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Zi(e, t) {
	return new e({
		type: "string",
		format: "nanoid",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function Qi(e, t) {
	return new e({
		type: "string",
		format: "cuid",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function $i(e, t) {
	return new e({
		type: "string",
		format: "cuid2",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ea(e, t) {
	return new e({
		type: "string",
		format: "ulid",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ta(e, t) {
	return new e({
		type: "string",
		format: "xid",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function na(e, t) {
	return new e({
		type: "string",
		format: "ksuid",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ra(e, t) {
	return new e({
		type: "string",
		format: "ipv4",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ia(e, t) {
	return new e({
		type: "string",
		format: "ipv6",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function aa(e, t) {
	return new e({
		type: "string",
		format: "cidrv4",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function oa(e, t) {
	return new e({
		type: "string",
		format: "cidrv6",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function sa(e, t) {
	return new e({
		type: "string",
		format: "base64",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ca(e, t) {
	return new e({
		type: "string",
		format: "base64url",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function la(e, t) {
	return new e({
		type: "string",
		format: "e164",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ua(e, t) {
	return new e({
		type: "string",
		format: "jwt",
		check: "string_format",
		abort: !1,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function da(e, t) {
	return new e({
		type: "string",
		format: "datetime",
		check: "string_format",
		offset: !1,
		local: !1,
		precision: null,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function fa(e, t) {
	return new e({
		type: "string",
		format: "date",
		check: "string_format",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function pa(e, t) {
	return new e({
		type: "string",
		format: "time",
		check: "string_format",
		precision: null,
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ma(e, t) {
	return new e({
		type: "string",
		format: "duration",
		check: "string_format",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ha(e, t) {
	return new e(Vi({
		type: "number",
		checks: [],
		...k(t)
	}));
}
// @__NO_SIDE_EFFECTS__
function ga(e, t) {
	return new e({
		type: "number",
		check: "number_format",
		abort: !1,
		format: "safeint",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function _a(e, t) {
	return new e({
		type: "boolean",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function va(e) {
	return new e({ type: "unknown" });
}
// @__NO_SIDE_EFFECTS__
function ya(e, t) {
	return new e({
		type: "never",
		...k(t)
	});
}
// @__NO_SIDE_EFFECTS__
function ba(e, t) {
	return new Dn({
		check: "less_than",
		...k(t),
		value: e,
		inclusive: !1
	});
}
// @__NO_SIDE_EFFECTS__
function xa(e, t) {
	return new Dn({
		check: "less_than",
		...k(t),
		value: e,
		inclusive: !0
	});
}
// @__NO_SIDE_EFFECTS__
function Sa(e, t) {
	return new On({
		check: "greater_than",
		...k(t),
		value: e,
		inclusive: !1
	});
}
// @__NO_SIDE_EFFECTS__
function Ca(e, t) {
	return new On({
		check: "greater_than",
		...k(t),
		value: e,
		inclusive: !0
	});
}
// @__NO_SIDE_EFFECTS__
function wa(e, t) {
	return new kn({
		check: "multiple_of",
		...k(t),
		value: e
	});
}
// @__NO_SIDE_EFFECTS__
function Ta(e, t) {
	return new jn({
		check: "max_length",
		...k(t),
		maximum: e
	});
}
// @__NO_SIDE_EFFECTS__
function Ea(e, t) {
	return new Mn({
		check: "min_length",
		...k(t),
		minimum: e
	});
}
// @__NO_SIDE_EFFECTS__
function Da(e, t) {
	return new Nn({
		check: "length_equals",
		...k(t),
		length: e
	});
}
// @__NO_SIDE_EFFECTS__
function Oa(e, t) {
	return new Fn({
		check: "string_format",
		format: "regex",
		...k(t),
		pattern: e
	});
}
// @__NO_SIDE_EFFECTS__
function ka(e) {
	return new In({
		check: "string_format",
		format: "lowercase",
		...k(e)
	});
}
// @__NO_SIDE_EFFECTS__
function Aa(e) {
	return new Ln({
		check: "string_format",
		format: "uppercase",
		...k(e)
	});
}
// @__NO_SIDE_EFFECTS__
function ja(e, t) {
	return new Rn({
		check: "string_format",
		format: "includes",
		...k(t),
		includes: e
	});
}
// @__NO_SIDE_EFFECTS__
function Ma(e, t) {
	return new zn({
		check: "string_format",
		format: "starts_with",
		...k(t),
		prefix: e
	});
}
// @__NO_SIDE_EFFECTS__
function Na(e, t) {
	return new Bn({
		check: "string_format",
		format: "ends_with",
		...k(t),
		suffix: e
	});
}
// @__NO_SIDE_EFFECTS__
function Pa(e) {
	return new Vn({
		check: "overwrite",
		tx: e
	});
}
// @__NO_SIDE_EFFECTS__
function Fa(e) {
	return /* @__PURE__ */ Pa((t) => t.normalize(e));
}
// @__NO_SIDE_EFFECTS__
function Ia() {
	return /* @__PURE__ */ Pa((e) => e.trim());
}
// @__NO_SIDE_EFFECTS__
function La() {
	return /* @__PURE__ */ Pa((e) => e.toLowerCase());
}
// @__NO_SIDE_EFFECTS__
function Ra() {
	return /* @__PURE__ */ Pa((e) => e.toUpperCase());
}
// @__NO_SIDE_EFFECTS__
function za() {
	return /* @__PURE__ */ Pa((e) => we(e));
}
// @__NO_SIDE_EFFECTS__
function Ba(e, t, n) {
	return new e({
		type: "array",
		element: t,
		...k(n)
	});
}
// @__NO_SIDE_EFFECTS__
function Va(e, t, n) {
	return new e({
		type: "custom",
		check: "custom",
		fn: t,
		...k(n)
	});
}
// @__NO_SIDE_EFFECTS__
function Ha(e, t) {
	let n = /* @__PURE__ */ Ua((t) => (t.addIssue = (e) => {
		if (typeof e == "string") t.issues.push(tt(e, t.value, n._zod.def));
		else {
			let r = e;
			r.fatal && (r.continue = !1), r.code ??= "custom", "input" in r || (r.input = t.value), r.inst ??= n, r.continue ??= !n._zod.def.abort, t.issues.push(tt(r));
		}
	}, e(t.value, t)), t);
	return n;
}
// @__NO_SIDE_EFFECTS__
function Ua(e, t) {
	let n = new L({
		check: "custom",
		...k(t)
	});
	return n._zod.check = e, n;
}
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/core/to-json-schema.js
function Wa(e, ...t) {
	for (let n of t) for (let t of Reflect.ownKeys(n)) Object.prototype.propertyIsEnumerable.call(n, t) && ve(e, t, n[t]);
	return e;
}
function Ga(e) {
	let t = e?.target ?? "draft-2020-12";
	return t === "draft-4" && (t = "draft-04"), t === "draft-7" && (t = "draft-07"), {
		processors: e.processors ?? {},
		metadataRegistry: e?.metadata ?? Bi,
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
function B(e, t, n, r, i) {
	let a = typeof t.unrepresentable == "function" ? t.unrepresentable({
		zodSchema: e,
		path: r.path,
		message: i
	}) : t.unrepresentable;
	if (a === "any") return !1;
	if (a === void 0 || a === "throw") throw Error(i);
	return Object.assign(n, a), !0;
}
function V(e, t, n = {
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
		a && (o.ref ||= a, V(a, t, r), t.seen.get(a).isParent = !0);
	}
	let c = t.metadataRegistry.get(e);
	return c && Wa(o.schema, c), t.io === "input" && H(e) && (delete o.schema.examples, delete o.schema.default), t.io === "input" && "_prefault" in o.schema && ((r = o.schema).default ?? (r.default = o.schema._prefault)), delete o.schema._prefault, t.seen.get(e).schema;
}
function Ka(e) {
	return e.replace(/~/g, "~0").replace(/\//g, "~1");
}
function qa(e, t) {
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
				ref: `${i("__shared")}#/${r}/${Ka(a)}`
			};
		}
		let i = `#/${r}/`;
		if (t[1] === n && !t[1].schema.id) return { ref: "#" };
		let a = t[1].schema.id ?? `__schema${e.counter++}`;
		return {
			defId: a,
			ref: i + Ka(a)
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
function Ja(e) {
	let t = e.anyOf;
	if (!Array.isArray(t) || t.length === 0 || e.type !== void 0) return;
	let n = [];
	for (let e of t) {
		if (!e || typeof e != "object") return;
		Ja(e);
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
var Ya = /* @__PURE__ */ new Set([
	"type",
	"properties",
	"required",
	"additionalProperties"
]), Xa = ["oneOf", "anyOf"];
function Za(e) {
	let t = e.additionalProperties;
	return t === void 0 || t === !1 || typeof t != "object" || !t ? null : Object.keys(t).length ? t : null;
}
function Qa(e) {
	let t = [];
	for (let n of e) {
		if (typeof n != "object" || n.type !== "object") return null;
		for (let e in n) if (!Ya.has(e)) return null;
		t.push(n);
	}
	let n = {}, r = /* @__PURE__ */ new Set();
	for (let e of t) {
		for (let r in e.properties) {
			if (Object.prototype.hasOwnProperty.call(n, r)) continue;
			let e = [];
			for (let n of t) {
				let t = n.properties?.[r] ?? Za(n);
				t != null && (e.some((e) => JSON.stringify(e) === JSON.stringify(t)) || e.push(t));
			}
			ve(n, r, e.length === 1 ? e[0] : Qa(e) ?? { allOf: e });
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
			let t = Za(n);
			t && !e.some((e) => JSON.stringify(e) === JSON.stringify(t)) && e.push(t);
		}
		e.length === 1 ? i.additionalProperties = e[0] : e.length > 1 && (i.additionalProperties = { allOf: e });
	}
	return i;
}
function $a(e) {
	let t = e.allOf;
	if (!Array.isArray(t) || t.length < 2) return;
	for (let t of Ya) if (t in e) return;
	let n = t.filter((e) => Xa.some((t) => Array.isArray(e[t]))), r = null;
	if (!n.length) r = Qa(t);
	else {
		let e = n[0], i = Xa.find((t) => Array.isArray(e[t]));
		if (Object.keys(e).length !== 1) return;
		let a = t.filter((t) => t !== e), o = e[i].map((e) => Qa([...a, e]));
		if (o.some((e) => !e)) return;
		r = { [i]: o };
	}
	r && (delete e.allOf, Wa(e, r));
}
function eo(e, t) {
	let n = e.seen.get(t);
	if (!n) throw Error("Unprocessed schema. This is a bug in Zod.");
	let r = (t) => {
		let n = e.seen.get(t);
		if (n.ref === null) return;
		let i = n.def ?? n.schema, a = { ...i }, o = n.ref;
		if (n.ref = null, o) {
			r(o);
			let n = e.seen.get(o), s = n.schema;
			if (s.$ref && (e.target === "draft-07" || e.target === "draft-04" || e.target === "openapi-3.0") ? (i.allOf = i.allOf ?? [], i.allOf.push(s)) : Wa(i, s), Wa(i, a), t._zod.parent === o) for (let e in i) e !== "$ref" && e !== "allOf" && (e in a || delete i[e]);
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
		if (e.target !== "openapi-3.0") for (let t of e.seen.entries()) Ja(t[1].def ?? t[1].schema);
		for (let t of e.deferred) t();
		if (e.intersections.length) {
			let t = /* @__PURE__ */ new Map();
			for (let n of e.seen.values()) for (let e of [n.schema, n.def]) {
				let n = e?.allOf;
				if (!Array.isArray(n)) continue;
				let r = t.get(n);
				r ? r.push(e) : t.set(n, [e]);
			}
			for (let n of e.intersections) for (let e of t.get(n) ?? []) $a(e);
		}
	}
	let i = {};
	if (e.target === "draft-2020-12" ? i.$schema = "https://json-schema.org/draft/2020-12/schema" : e.target === "draft-07" ? i.$schema = "http://json-schema.org/draft-07/schema#" : e.target === "draft-04" ? i.$schema = "http://json-schema.org/draft-04/schema#" : e.target, e.external?.uri) {
		let n = e.external.registry.get(t)?.id;
		if (!n) throw Error("Schema is missing an `id` property");
		i.$id = e.external.uri(n);
	}
	Wa(i, n.defId ? n.schema : n.def ?? n.schema);
	let a = e.metadataRegistry.get(t)?.id;
	a !== void 0 && i.id === a && delete i.id;
	let o = e.external?.defs ?? {};
	if (!e.external || e.sharedEmitDoneFor !== e.external) for (let t of e.seen.entries()) {
		let e = t[1];
		e.def && e.defId && (e.def.id === e.defId && delete e.def.id, ve(o, e.defId, e.def));
	}
	e.external && (e.sharedEmitDoneFor = e.external), e.external || Object.keys(o).length > 0 && (e.target === "draft-2020-12" ? i.$defs = o : i.definitions = o);
	try {
		let n = JSON.parse(JSON.stringify(i));
		return Object.defineProperty(n, "~standard", {
			value: {
				...t["~standard"],
				jsonSchema: {
					input: no(t, "input", e.processors),
					output: no(t, "output", e.processors)
				}
			},
			enumerable: !1,
			writable: !1
		}), n;
	} catch {
		throw Error("Error converting schema to JSON.");
	}
}
function H(e, t) {
	let n = t ?? { seen: /* @__PURE__ */ new Set() };
	if (n.seen.has(e)) return !1;
	n.seen.add(e);
	let r = e._zod.def;
	if (r.type === "transform") return !0;
	if (r.type === "array") return H(r.element, n);
	if (r.type === "set") return H(r.valueType, n);
	if (r.type === "lazy") return H(r.getter(), n);
	if (r.type === "promise" || r.type === "optional" || r.type === "nonoptional" || r.type === "nullable" || r.type === "readonly" || r.type === "default" || r.type === "prefault" || r.type === "catch") return H(r.innerType, n);
	if (r.type === "intersection") return H(r.left, n) || H(r.right, n);
	if (r.type === "record" || r.type === "map") return H(r.keyType, n) || H(r.valueType, n);
	if (r.type === "pipe") return e._zod.traits.has("$ZodCodec") ? !0 : H(r.in, n) || H(r.out, n);
	if (r.type === "object") {
		for (let e in r.shape) if (H(r.shape[e], n)) return !0;
		return !1;
	}
	if (r.type === "union") {
		for (let e of r.options) if (H(e, n)) return !0;
		return !1;
	}
	if (r.type === "tuple") {
		for (let e of r.items) if (H(e, n)) return !0;
		return !!(r.rest && H(r.rest, n));
	}
	return !1;
}
var to = (e, t = {}) => (n) => {
	let r = Ga({
		...n,
		processors: t
	});
	return V(e, r), qa(r, e), eo(r, e);
}, no = (e, t, n = {}) => (r) => {
	let { libraryOptions: i, target: a } = r ?? {}, o = Ga({
		...i ?? {},
		target: a,
		io: t,
		processors: n
	});
	return V(e, o), qa(o, e), eo(o, e);
}, ro = (e, t, n) => {
	(e[t] === void 0 || n > e[t]) && (e[t] = n);
}, io = (e, t, n) => {
	(e[t] === void 0 || n < e[t]) && (e[t] = n);
}, ao = (e, t) => {
	ro(e, "minimum", t), io(e, "maximum", t);
}, oo = (e, t) => {
	e.multipleOf ??= [], e.multipleOf.includes(t) || e.multipleOf.push(t);
}, so = (e, t) => {
	e.patterns ??= /* @__PURE__ */ new Set(), e.patterns.add(t);
}, co = (e, t) => {
	e.mime = e.mime ? e.mime.filter((e) => t.includes(e)) : [...t];
}, lo = (e, t) => {
	e.format = t, t.includes("int") && (e.isInt = !0);
}, uo = (e, t) => ro(e, "minimum", t.minimum), fo = (e, t) => io(e, "maximum", t.maximum), po = (e) => (t, n) => {
	lo(t, n.format);
	let [r, i] = e[n.format];
	ro(t, "minimum", r), io(t, "maximum", i);
}, mo = {
	greater_than: (e, t) => ro(e, t.inclusive ? "minimum" : "exclusiveMinimum", t.value),
	less_than: (e, t) => io(e, t.inclusive ? "maximum" : "exclusiveMaximum", t.value),
	multiple_of: (e, t) => oo(e, t.value),
	number_format: po(Pe),
	bigint_format: po(Fe),
	min_length: uo,
	max_length: fo,
	length_equals: (e, t) => ao(e, t.length),
	min_size: uo,
	max_size: fo,
	size_equals: (e, t) => ao(e, t.size),
	string_format: (e, t) => {
		lo(e, t.format), t.pattern && so(e, t.pattern), (t.format === "base64" || t.format === "base64url") && (e.contentEncoding = t.format), (t.local || t.precision === -1) && (e.laxFormat = !0);
	},
	mime_type: (e, t) => co(e, t.mime)
};
function U(e) {
	let t = {}, n = e._zod.def, r = e._zod.traits.has("$ZodCheck") ? [e, ...n.checks ?? []] : n.checks ?? [];
	for (let e of r) mo[e._zod.def.check]?.(t, e._zod.def);
	let i = e._zod.bag;
	i.minimum !== void 0 && ro(t, "minimum", i.minimum), i.exclusiveMinimum !== void 0 && ro(t, "exclusiveMinimum", i.exclusiveMinimum), i.maximum !== void 0 && io(t, "maximum", i.maximum), i.exclusiveMaximum !== void 0 && io(t, "exclusiveMaximum", i.exclusiveMaximum), i.multipleOf !== void 0 && oo(t, i.multipleOf), i.format !== void 0 && (t.format ??= i.format, i.format.includes("int") && (t.isInt = !0)), i.mime && co(t, i.mime);
	for (let e of i.patterns ?? []) so(t, e);
	return t;
}
var ho = {
	guid: "uuid",
	url: "uri",
	datetime: "date-time",
	json_string: "json-string",
	regex: ""
}, go = /* @__PURE__ */ new Map([[wr, un], [Er, dn]]), _o = (e) => go.get(e) ?? e, vo = (e, t, n, r) => {
	let i = n;
	i.type = "string";
	let { minimum: a, maximum: o, format: s, patterns: c, contentEncoding: l, laxFormat: u } = U(e);
	if (typeof a == "number" && (i.minLength = a), typeof o == "number" && (i.maxLength = o), s && (i.format = ho[s] ?? s, i.format === "" && delete i.format, (s === "time" || u) && delete i.format), l && (i.contentEncoding = l), c && c.size > 0) {
		let e = [...c].map(_o);
		e.length === 1 ? i.pattern = e[0].source : e.length > 1 && (i.allOf = [...e.map((e) => ({
			...t.target === "draft-07" || t.target === "draft-04" || t.target === "openapi-3.0" ? { type: "string" } : {},
			pattern: e.source
		}))]);
	}
}, yo = (e, t, n, r) => {
	let i = n, { minimum: a, maximum: o, multipleOf: s, exclusiveMaximum: c, exclusiveMinimum: l, isInt: u } = U(e);
	i.type = u ? "integer" : "number";
	let d = typeof l == "number" && l >= (a ?? -1e400), f = typeof c == "number" && c <= (o ?? 1e400), p = t.target === "draft-04" || t.target === "openapi-3.0";
	if (d ? p ? (i.minimum = l, i.exclusiveMinimum = !0) : i.exclusiveMinimum = l : typeof a == "number" && (i.minimum = a), f ? p ? (i.maximum = c, i.exclusiveMaximum = !0) : i.exclusiveMaximum = c : typeof o == "number" && (i.maximum = o), s) {
		let n = /* @__PURE__ */ new Set();
		for (let a of s) Number.isFinite(a) && a !== 0 ? n.add(Math.abs(a)) : B(e, t, i, r, `A multipleOf divisor of ${a} cannot be represented in JSON Schema`);
		let [a, ...o] = n;
		a !== void 0 && (i.multipleOf = a), o.length && (i.allOf = [...i.allOf ?? [], ...o.map((e) => ({ multipleOf: e }))]);
	}
}, bo = (e, t, n, r) => {
	n.type = "boolean";
}, xo = (e, t, n, r) => {
	n.not = {};
}, So = (e, t, n, r) => {
	let i = de(e._zod.def.entries);
	i.length === 0 ? n.not = {} : (i.every((e) => typeof e == "number") && (n.type = "number"), i.every((e) => typeof e == "string") && (n.type = "string"), n.enum = i);
}, Co = (e, t, n, r) => {
	let i = e._zod.def;
	if (i.values.length === 0) {
		n.not = {};
		return;
	}
	let a = [];
	for (let o of i.values) if (o === void 0) {
		if (B(e, t, n, r, "Literal `undefined` cannot be represented in JSON Schema")) return;
	} else if (typeof o == "bigint") {
		if (B(e, t, n, r, "BigInt literals cannot be represented in JSON Schema")) return;
		a.push(Number(o));
	} else a.push(o);
	if (a.length !== 0) {
		if (a.length === 1) {
			let e = a[0];
			n.type = e === null ? "null" : typeof e, t.target === "draft-04" || t.target === "openapi-3.0" ? n.enum = [e] : n.const = e;
		} else a.every((e) => typeof e == "number") && (n.type = "number"), a.every((e) => typeof e == "string") && (n.type = "string"), a.every((e) => typeof e == "boolean") && (n.type = "boolean"), a.every((e) => e === null) && (n.type = "null"), n.enum = a;
	}
}, wo = (e, t, n, r) => {
	B(e, t, n, r, "Custom types cannot be represented in JSON Schema");
}, To = (e, t, n, r) => {
	B(e, t, n, r, "Transforms cannot be represented in JSON Schema");
}, Eo = (e, t, n, r) => {
	let i = n, a = e._zod.def, { minimum: o, maximum: s } = U(e);
	typeof o == "number" && (i.minItems = o), typeof s == "number" && (i.maxItems = s), i.type = "array", i.items = V(a.element, t, {
		...r,
		path: [...r.path, "items"]
	});
};
function Do(e) {
	let t = e._zod.def;
	return t.type === "pipe" && t.in._zod.traits.has("$ZodTransform") ? Do(t.out) : t.type === "catch" ? Do(t.innerType) : e._zod.optin;
}
var Oo = (e, t, n, r) => {
	let i = n, a = e._zod.def, o = a.shape;
	if (Object.getOwnPropertySymbols(o).length && B(e, t, i, r, "Symbol keys cannot be represented in JSON Schema")) return;
	i.type = "object", i.properties = {};
	for (let e in o) ve(i.properties, e, V(o[e], t, {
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
		(t.io === "input" ? Do(n) === void 0 : n._zod.optout === void 0) && s.push(e);
	}
	s.length > 0 && (i.required = s), a.catchall?._zod.def.type === "never" ? i.additionalProperties = !1 : a.catchall ? a.catchall && (i.additionalProperties = V(a.catchall, t, {
		...r,
		path: [...r.path, "additionalProperties"]
	})) : t.io === "output" && (i.additionalProperties = !1);
}, ko = (e, t, n, r) => {
	let i = e._zod.def, a = i.inclusive === !1, o = i.options.map((e, n) => V(e, t, {
		...r,
		path: [
			...r.path,
			a ? "oneOf" : "anyOf",
			n
		]
	}));
	a ? n.oneOf = o : n.anyOf = o;
}, Ao = (e, t, n, r) => {
	let i = e._zod.def, a = V(i.left, t, {
		...r,
		path: [
			...r.path,
			"allOf",
			0
		]
	}), o = V(i.right, t, {
		...r,
		path: [
			...r.path,
			"allOf",
			1
		]
	}), s = (e) => "allOf" in e && Object.keys(e).length === 1, c = [...s(a) ? a.allOf : [a], ...s(o) ? o.allOf : [o]];
	n.allOf = c, t.intersections.push(c);
}, jo = (e, t, n, r) => {
	let i = e._zod.def, a = V(i.innerType, t, r), o = t.seen.get(e);
	t.target === "openapi-3.0" ? (o.ref = i.innerType, n.nullable = !0) : n.anyOf = [a, { type: "null" }];
}, Mo = (e, t, n, r) => {
	let i = e._zod.def;
	V(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
}, No = Symbol();
function Po(e, t, n, r, i) {
	let a = !1, o = JSON.stringify(e, (e, t) => typeof t == "bigint" ? (a = !0, null) : t);
	return a ? (B(t, n, r, i, "BigInt defaults cannot be represented in JSON Schema"), No) : JSON.parse(o);
}
var Fo = (e, t, n, r) => {
	let i = e._zod.def;
	V(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
	let o = Po(i.defaultValue, e, t, n, r);
	o !== No && (n.default = o);
}, Io = (e, t, n, r) => {
	let i = e._zod.def;
	V(i.innerType, t, r);
	let a = t.seen.get(e);
	if (a.ref = i.innerType, t.io !== "input") return;
	let o = Po(i.defaultValue, e, t, n, r);
	o !== No && (n._prefault = o);
}, Lo = (e, t, n, r) => {
	let i = e._zod.def;
	V(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
	let o;
	try {
		o = i.catchValue(void 0);
	} catch {
		B(e, t, n, r, "Dynamic catch values are not supported in JSON Schema");
		return;
	}
	n.default = o;
}, Ro = (e, t, n, r) => {
	let i = e._zod.def, a = i.in._zod.traits.has("$ZodTransform"), o = t.io === "input" ? a ? i.out : i.in : i.out;
	V(o, t, r);
	let s = t.seen.get(e);
	s.ref = o;
}, zo = (e, t, n, r) => {
	let i = e._zod.def;
	V(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType, n.readOnly = !0;
}, Bo = (e, t, n, r) => {
	let i = e._zod.def;
	V(i.innerType, t, r);
	let a = t.seen.get(e);
	a.ref = i.innerType;
}, Vo = /* @__PURE__ */ new WeakSet([Object.prototype, Error.prototype]);
function Ho(e, t, n) {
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
var W = /*@__PURE__*/ N("ZodError", (e, t) => {
	Ct.init(e, t), e.name = "ZodError";
	let n = Object.getPrototypeOf(e);
	Vo.has(n) || (Vo.add(n), Ho(n, "format", (e) => (t) => Et(e, t)), Ho(n, "flatten", (e) => (t) => Tt(e, t)), Ho(n, "addIssue", (e) => (t) => {
		e.issues.push(t), e.message = JSON.stringify(e.issues, fe, 2);
	}), Ho(n, "addIssues", (e) => (t) => {
		e.issues.push(...t), e.message = JSON.stringify(e.issues, fe, 2);
	}), Object.defineProperty(n, "isEmpty", {
		configurable: !0,
		enumerable: !1,
		get() {
			return this.issues.length === 0;
		}
	}));
}, void 0, { Parent: Error }), Uo = /* @__PURE__ */ Ot(W), Wo = /* @__PURE__ */ kt(W), Go = /* @__PURE__ */ At(W), Ko = /* @__PURE__ */ Mt(W), qo = /* @__PURE__ */ Rt(W), Jo = /* @__PURE__ */ zt(W), Yo = /* @__PURE__ */ Bt(W), Xo = /* @__PURE__ */ Vt(W), Zo = /* @__PURE__ */ Ht(W), Qo = /* @__PURE__ */ Ut(W), $o = /* @__PURE__ */ Wt(W), es = /* @__PURE__ */ Gt(W);
// node_modules/.pnpm/zod@4.6.7/node_modules/zod/v4/classic/schemas.js
function ts() {
	F.localeError || I(Ii());
}
function ns() {
	F.memoizer || I({ memoizer: Ni() });
}
var G = /*@__PURE__*/ N("ZodType", (e, t) => (ts(), R.init(e, t), e.def = t, e.type = t.type, e), {
	check(...e) {
		let t = this.def;
		return this.clone(D(t, { checks: [...t.checks ?? [], ...e.map((e) => typeof e == "function" ? { _zod: {
			check: e,
			def: { check: "custom" },
			onattach: []
		} } : e)] }), { parent: !0 });
	},
	with(...e) {
		return this.check(...e);
	},
	clone(e, t) {
		return O(this, e, t);
	},
	brand() {
		return this;
	},
	register(e, t) {
		return e.add(this, t), this;
	},
	refine(e, t) {
		return this.check(mc(e, t));
	},
	superRefine(e, t) {
		return this.check(hc(e, t));
	},
	overwrite(e) {
		return this.check(/* @__PURE__ */ Pa(e));
	},
	optional() {
		return Xs(this);
	},
	exactOptional() {
		return Qs(this);
	},
	nullable() {
		return ec(this);
	},
	nullish() {
		return Xs(ec(this));
	},
	nonoptional(e) {
		return oc(this, e);
	},
	array() {
		return Y(this);
	},
	or(e) {
		return Bs([this, e]);
	},
	and(e) {
		return Hs(this, e);
	},
	transform(e) {
		return uc(this, Js(e));
	},
	default(e) {
		return nc(this, e);
	},
	prefault(e) {
		return ic(this, e);
	},
	catch(e) {
		return cc(this, e);
	},
	pipe(e) {
		return uc(this, e);
	},
	readonly() {
		return fc(this);
	},
	describe(e) {
		let t = this.clone();
		return Bi.add(t, { description: e }), t;
	},
	meta(...e) {
		if (e.length === 0) return Bi.get(this);
		let t = this.clone();
		return Bi.add(t, e[0]), t;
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
		return rt(this, "~standard", {
			...Kn(this),
			jsonSchema: {
				input: no(this, "input"),
				output: no(this, "output")
			}
		});
	},
	set "~standard"(e) {
		j(this, "~standard", e);
	},
	parse: function e(t, n) {
		return Uo(this, t, n, { callee: e });
	},
	parseAsync: async function e(t, n) {
		return await Wo(this, t, n, { callee: e });
	},
	safeParse(e, t) {
		return Go(this, e, t);
	},
	async safeParseAsync(e, t) {
		return Ko(this, e, t);
	},
	get spa() {
		return this?.safeParseAsync;
	},
	set spa(e) {
		j(this, "spa", e);
	},
	validate(e, t) {
		return Ft(this, e, t);
	},
	validateAsync(e, t) {
		return Lt(this, e, t);
	},
	encode: function e(t, n) {
		return qo(this, t, n, { callee: e });
	},
	decode: function e(t, n) {
		return Jo(this, t, n, { callee: e });
	},
	encodeAsync: async function e(t, n) {
		return await Yo(this, t, n, { callee: e });
	},
	decodeAsync: async function e(t, n) {
		return await Xo(this, t, n, { callee: e });
	},
	safeEncode(e, t) {
		return Zo(this, e, t);
	},
	safeDecode(e, t) {
		return Qo(this, e, t);
	},
	async safeEncodeAsync(e, t) {
		return $o(this, e, t);
	},
	async safeDecodeAsync(e, t) {
		return es(this, e, t);
	},
	toJSONSchema(e) {
		return to(this, {})(e);
	},
	get description() {
		return Bi.get(this)?.description;
	},
	get _def() {
		return this._zod.def;
	}
}), rs = /*@__PURE__*/ N("_ZodString", (e, t) => {
	qn.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => vo(e, t, n, r);
}, /*@__PURE__*/ it({
	format: (e) => U(e).format ?? null,
	minLength: (e) => U(e).minimum ?? null,
	maxLength: (e) => U(e).maximum ?? null
}, {
	regex(...e) {
		return this.check(/* @__PURE__ */ Oa(...e));
	},
	includes(...e) {
		return this.check(/* @__PURE__ */ ja(...e));
	},
	startsWith(...e) {
		return this.check(/* @__PURE__ */ Ma(...e));
	},
	endsWith(...e) {
		return this.check(/* @__PURE__ */ Na(...e));
	},
	min(...e) {
		return this.check(/* @__PURE__ */ Ea(...e));
	},
	max(...e) {
		return this.check(/* @__PURE__ */ Ta(...e));
	},
	length(...e) {
		return this.check(/* @__PURE__ */ Da(...e));
	},
	nonempty(...e) {
		return this.check(/* @__PURE__ */ Ea(1, ...e));
	},
	lowercase(e) {
		return this.check(/* @__PURE__ */ ka(e));
	},
	uppercase(e) {
		return this.check(/* @__PURE__ */ Aa(e));
	},
	trim() {
		return this.check(/* @__PURE__ */ Ia());
	},
	normalize(...e) {
		return this.check(/* @__PURE__ */ Fa(...e));
	},
	toLowerCase() {
		return this.check(/* @__PURE__ */ La());
	},
	toUpperCase() {
		return this.check(/* @__PURE__ */ Ra());
	},
	slugify() {
		return this.check(/* @__PURE__ */ za());
	}
})), is = /*@__PURE__*/ N("ZodString", (e, t) => {
	qn.init(e, t), rs.init(e, t);
}, {
	email(e) {
		return this.check(/* @__PURE__ */ Ui(ls, e));
	},
	url(e) {
		return this.check(/* @__PURE__ */ Yi(fs, e));
	},
	jwt(e) {
		return this.check(/* @__PURE__ */ ua(Ds, e));
	},
	emoji(e) {
		return this.check(/* @__PURE__ */ Xi(ps, e));
	},
	guid(e) {
		return this.check(/* @__PURE__ */ Wi(us, e));
	},
	uuid(e) {
		return this.check(/* @__PURE__ */ Gi(ds, e));
	},
	uuidv4(e) {
		return this.check(/* @__PURE__ */ Ki(ds, e));
	},
	uuidv6(e) {
		return this.check(/* @__PURE__ */ qi(ds, e));
	},
	uuidv7(e) {
		return this.check(/* @__PURE__ */ Ji(ds, e));
	},
	nanoid(e) {
		return this.check(/* @__PURE__ */ Zi(ms, e));
	},
	cuid(e) {
		return this.check(/* @__PURE__ */ Qi(hs, e));
	},
	cuid2(e) {
		return this.check(/* @__PURE__ */ $i(gs, e));
	},
	ulid(e) {
		return this.check(/* @__PURE__ */ ea(_s, e));
	},
	base64(e) {
		return this.check(/* @__PURE__ */ sa(ws, e));
	},
	base64url(e) {
		return this.check(/* @__PURE__ */ ca(Ts, e));
	},
	xid(e) {
		return this.check(/* @__PURE__ */ ta(vs, e));
	},
	ksuid(e) {
		return this.check(/* @__PURE__ */ na(ys, e));
	},
	ipv4(e) {
		return this.check(/* @__PURE__ */ ra(bs, e));
	},
	ipv6(e) {
		return this.check(/* @__PURE__ */ ia(xs, e));
	},
	cidrv4(e) {
		return this.check(/* @__PURE__ */ aa(Ss, e));
	},
	cidrv6(e) {
		return this.check(/* @__PURE__ */ oa(Cs, e));
	},
	e164(e) {
		return this.check(/* @__PURE__ */ la(Es, e));
	},
	datetime(e) {
		return this.check(/* @__PURE__ */ da(as, e));
	},
	date(e) {
		return this.check(/* @__PURE__ */ fa(os, e));
	},
	time(e) {
		return this.check(/* @__PURE__ */ pa(ss, e));
	},
	duration(e) {
		return this.check(/* @__PURE__ */ ma(cs, e));
	}
});
function K(e) {
	return /* @__PURE__ */ Hi(is, e);
}
var q = /*@__PURE__*/ N("ZodStringFormat", (e, t) => {
	z.init(e, t), rs.init(e, t);
}), as = /*@__PURE__*/ N("ZodISODateTime", (e, t) => {
	fr.init(e, t), q.init(e, t);
}), os = /*@__PURE__*/ N("ZodISODate", (e, t) => {
	pr.init(e, t), q.init(e, t);
}), ss = /*@__PURE__*/ N("ZodISOTime", (e, t) => {
	mr.init(e, t), q.init(e, t);
}), cs = /*@__PURE__*/ N("ZodISODuration", (e, t) => {
	hr.init(e, t), q.init(e, t);
}), ls = /*@__PURE__*/ N("ZodEmail", (e, t) => {
	Xn.init(e, t), q.init(e, t);
}), us = /*@__PURE__*/ N("ZodGUID", (e, t) => {
	Jn.init(e, t), q.init(e, t);
}), ds = /*@__PURE__*/ N("ZodUUID", (e, t) => {
	Yn.init(e, t), q.init(e, t);
}), fs = /*@__PURE__*/ N("ZodURL", (e, t) => {
	ir.init(e, t), q.init(e, t);
}), ps = /*@__PURE__*/ N("ZodEmoji", (e, t) => {
	ar.init(e, t), q.init(e, t);
}), ms = /*@__PURE__*/ N("ZodNanoID", (e, t) => {
	or.init(e, t), q.init(e, t);
}), hs = /*@__PURE__*/ N("ZodCUID", (e, t) => {
	sr.init(e, t), q.init(e, t);
}), gs = /*@__PURE__*/ N("ZodCUID2", (e, t) => {
	cr.init(e, t), q.init(e, t);
}), _s = /*@__PURE__*/ N("ZodULID", (e, t) => {
	lr.init(e, t), q.init(e, t);
}), vs = /*@__PURE__*/ N("ZodXID", (e, t) => {
	ur.init(e, t), q.init(e, t);
}), ys = /*@__PURE__*/ N("ZodKSUID", (e, t) => {
	dr.init(e, t), q.init(e, t);
}), bs = /*@__PURE__*/ N("ZodIPv4", (e, t) => {
	gr.init(e, t), q.init(e, t);
}), xs = /*@__PURE__*/ N("ZodIPv6", (e, t) => {
	yr.init(e, t), q.init(e, t);
}), Ss = /*@__PURE__*/ N("ZodCIDRv4", (e, t) => {
	br.init(e, t), q.init(e, t);
}), Cs = /*@__PURE__*/ N("ZodCIDRv6", (e, t) => {
	Sr.init(e, t), q.init(e, t);
}), ws = /*@__PURE__*/ N("ZodBase64", (e, t) => {
	Tr.init(e, t), q.init(e, t);
}), Ts = /*@__PURE__*/ N("ZodBase64URL", (e, t) => {
	Or.init(e, t), q.init(e, t);
}), Es = /*@__PURE__*/ N("ZodE164", (e, t) => {
	kr.init(e, t), q.init(e, t);
}), Ds = /*@__PURE__*/ N("ZodJWT", (e, t) => {
	jr.init(e, t), q.init(e, t);
}), Os = /*@__PURE__*/ N("ZodNumber", (e, t) => {
	Mr.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => yo(e, t, n, r), e.isFinite = !0;
}, /*@__PURE__*/ it({
	minValue: (e) => {
		let { minimum: t, exclusiveMinimum: n } = U(e);
		return Math.max(t ?? -1e400, n ?? -1e400);
	},
	maxValue: (e) => {
		let { maximum: t, exclusiveMaximum: n } = U(e);
		return Math.min(t ?? 1e400, n ?? 1e400);
	},
	isInt: (e) => {
		let { isInt: t, multipleOf: n } = U(e);
		return !!t || !!n?.some(Number.isSafeInteger);
	},
	format: (e) => U(e).format ?? null
}, {
	gt(e, t) {
		return this.check(/* @__PURE__ */ Sa(e, t));
	},
	gte(e, t) {
		return this.check(/* @__PURE__ */ Ca(e, t));
	},
	min(e, t) {
		return this.check(/* @__PURE__ */ Ca(e, t));
	},
	lt(e, t) {
		return this.check(/* @__PURE__ */ ba(e, t));
	},
	lte(e, t) {
		return this.check(/* @__PURE__ */ xa(e, t));
	},
	max(e, t) {
		return this.check(/* @__PURE__ */ xa(e, t));
	},
	int(e) {
		return this.check(As(e));
	},
	safe(e) {
		return this.check(As(e));
	},
	positive(e) {
		return this.check(/* @__PURE__ */ Sa(0, e));
	},
	nonnegative(e) {
		return this.check(/* @__PURE__ */ Ca(0, e));
	},
	negative(e) {
		return this.check(/* @__PURE__ */ ba(0, e));
	},
	nonpositive(e) {
		return this.check(/* @__PURE__ */ xa(0, e));
	},
	multipleOf(e, t) {
		return this.check(/* @__PURE__ */ wa(e, t));
	},
	step(e, t) {
		return this.check(/* @__PURE__ */ wa(e, t));
	},
	finite() {
		return this;
	}
}));
function J(e) {
	return /* @__PURE__ */ ha(Os, e);
}
var ks = /*@__PURE__*/ N("ZodNumberFormat", (e, t) => {
	Nr.init(e, t), Os.init(e, t);
});
function As(e) {
	return /* @__PURE__ */ ga(ks, e);
}
var js = /*@__PURE__*/ N("ZodBoolean", (e, t) => {
	Pr.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => bo(e, t, n, r);
});
function Ms(e) {
	return /* @__PURE__ */ _a(js, e);
}
var Ns = /*@__PURE__*/ N("ZodUnknown", (e, t) => {
	Fr.init(e, t), G.init(e, t), e._zod.processJSONSchema = (e, t, n) => void 0;
});
function Ps() {
	return /* @__PURE__ */ va(Ns);
}
var Fs = /*@__PURE__*/ N("ZodNever", (e, t) => {
	Ir.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => xo(e, t, n, r);
});
function Is(e) {
	return /* @__PURE__ */ ya(Fs, e);
}
var Ls = /*@__PURE__*/ N("ZodArray", (e, t) => {
	ns(), Br.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Eo(e, t, n, r), e.element = t.element;
}, {
	min(e, t) {
		return this.check(/* @__PURE__ */ Ea(e, t));
	},
	nonempty(e) {
		return this.check(/* @__PURE__ */ Ea(1, e));
	},
	max(e, t) {
		return this.check(/* @__PURE__ */ Ta(e, t));
	},
	length(e, t) {
		return this.check(/* @__PURE__ */ Da(e, t));
	},
	unwrap() {
		return this.element;
	}
});
function Y(e, t) {
	return /* @__PURE__ */ Ba(Ls, e, t);
}
var Rs = /*@__PURE__*/ N("ZodObject", (e, t) => {
	ns(), Kr.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Oo(e, t, n, r), ut(e, "shape", (e) => e._zod.def.shape, !1);
}, {
	keyof() {
		return Ws(Object.keys(this._zod.def.shape));
	},
	catchall(e) {
		return this.clone(D(this._zod.def, { catchall: e }));
	},
	passthrough() {
		return this.clone(D(this._zod.def, { catchall: Ps() }));
	},
	loose() {
		return this.clone(D(this._zod.def, { catchall: Ps() }));
	},
	strict() {
		return this.clone(D(this._zod.def, { catchall: Is() }));
	},
	strip() {
		return this.clone(D(this._zod.def, { catchall: void 0 }));
	},
	extend(e) {
		return ze(this, e);
	},
	safeExtend(e) {
		return Ve(this, e);
	},
	merge(e) {
		return He(this, e);
	},
	pick(e) {
		return Ie(this, e);
	},
	omit(e) {
		return Re(this, e);
	},
	partial(...e) {
		return Ue(Ys, this, e[0]);
	},
	exactPartial(...e) {
		return Ue(Zs, this, e[0], "exactPartial");
	},
	required(...e) {
		return We(ac, this, e[0]);
	}
});
function X(e, t) {
	return new Rs({
		type: "object",
		shape: e ?? {},
		...k(t)
	});
}
var zs = /*@__PURE__*/ N("ZodUnion", (e, t) => {
	Jr.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => ko(e, t, n, r), e.options = t.options;
});
function Bs(e, t) {
	return new zs({
		type: "union",
		options: e,
		...k(t)
	});
}
var Vs = /*@__PURE__*/ N("ZodIntersection", (e, t) => {
	Yr.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ao(e, t, n, r);
});
function Hs(e, t) {
	return new Vs({
		type: "intersection",
		left: e,
		right: t
	});
}
var Us = /*@__PURE__*/ N("ZodEnum", (e, t) => {
	Qr.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => So(e, t, n, r), e.enum = t.entries, e.options = [...e._zod.values];
	let n = new Set(Object.keys(t.entries));
	e.extract = (e, r) => {
		let i = {};
		for (let r of e) if (n.has(r)) i[r] = t.entries[r];
		else throw Error(`Key ${r} not found in enum`);
		return new Us({
			...t,
			checks: [],
			...k(r),
			entries: i
		});
	}, e.exclude = (e, r) => {
		let i = { ...t.entries };
		for (let t of e) if (n.has(t)) delete i[t];
		else throw Error(`Key ${t} not found in enum`);
		return new Us({
			...t,
			checks: [],
			...k(r),
			entries: i
		});
	};
});
function Ws(e, t) {
	return new Us({
		type: "enum",
		entries: Array.isArray(e) ? Object.fromEntries(e.map((e) => [e, e])) : e,
		...k(t)
	});
}
var Gs = /*@__PURE__*/ N("ZodLiteral", (e, t) => {
	$r.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Co(e, t, n, r), e.values = new Set(t.values), Object.defineProperty(e, "value", { get() {
		if (t.values.length > 1) throw Error("This schema contains multiple valid literal values. Use `.values` instead.");
		return t.values[0];
	} });
});
function Ks(e, t) {
	return new Gs({
		type: "literal",
		values: Array.isArray(e) ? e : [e],
		...k(t)
	});
}
var qs = /*@__PURE__*/ N("ZodTransform", (e, t) => {
	ns(), ei.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => To(e, t, n, r), e._zod.parse = (n, r) => {
		if (r.direction === "backward") throw new _t(e.constructor.name);
		n.addIssue = (r) => {
			if (typeof r == "string") n.issues.push(tt(r, n.value, t));
			else {
				let t = r;
				t.fatal && (t.continue = !1), t.code ??= "custom", "input" in t || (t.input = n.value), t.inst ??= e, n.issues.push(tt(t));
			}
		};
		let i = t.transform(n.value, n);
		return i instanceof Promise ? i.then((e) => (n.value = e, n)) : (n.value = i, n);
	};
});
function Js(e) {
	return new qs({
		type: "transform",
		transform: e
	});
}
var Ys = /*@__PURE__*/ N("ZodOptional", (e, t) => {
	ni.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Bo(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function Xs(e) {
	return new Ys({
		type: "optional",
		innerType: e
	});
}
var Zs = /*@__PURE__*/ N("ZodExactOptional", (e, t) => {
	ri.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Bo(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function Qs(e) {
	return new Zs({
		type: "optional",
		innerType: e
	});
}
var $s = /*@__PURE__*/ N("ZodNullable", (e, t) => {
	ii.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => jo(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function ec(e) {
	return new $s({
		type: "nullable",
		innerType: e
	});
}
var tc = /*@__PURE__*/ N("ZodDefault", (e, t) => {
	ai.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Fo(e, t, n, r), e.unwrap = () => e._zod.def.innerType, e.removeDefault = e.unwrap;
});
function nc(e, t) {
	return new tc({
		type: "default",
		innerType: e,
		get defaultValue() {
			return typeof t == "function" ? t() : ke(t);
		}
	});
}
var rc = /*@__PURE__*/ N("ZodPrefault", (e, t) => {
	si.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Io(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function ic(e, t) {
	return new rc({
		type: "prefault",
		innerType: e,
		get defaultValue() {
			return typeof t == "function" ? t() : ke(t);
		}
	});
}
var ac = /*@__PURE__*/ N("ZodNonOptional", (e, t) => {
	ci.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Mo(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function oc(e, t) {
	return new ac({
		type: "nonoptional",
		innerType: e,
		...k(t)
	});
}
var sc = /*@__PURE__*/ N("ZodCatch", (e, t) => {
	di.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Lo(e, t, n, r), e.unwrap = () => e._zod.def.innerType, e.removeCatch = e.unwrap;
});
function cc(e, t) {
	return new sc({
		type: "catch",
		innerType: e,
		catchValue: typeof t == "function" ? t : ft(t)
	});
}
var lc = /*@__PURE__*/ N("ZodPipe", (e, t) => {
	fi.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => Ro(e, t, n, r), e.in = t.in, e.out = t.out;
});
function uc(e, t) {
	return new lc({
		type: "pipe",
		in: e,
		out: t
	});
}
var dc = /*@__PURE__*/ N("ZodReadonly", (e, t) => {
	mi.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => zo(e, t, n, r), e.unwrap = () => e._zod.def.innerType;
});
function fc(e) {
	return new dc({
		type: "readonly",
		innerType: e
	});
}
var pc = /*@__PURE__*/ N("ZodCustom", (e, t) => {
	gi.init(e, t), G.init(e, t), e._zod.processJSONSchema = (t, n, r) => wo(e, t, n, r);
});
function mc(e, t = {}) {
	return /* @__PURE__ */ Va(pc, e, t);
}
function hc(e, t) {
	return /* @__PURE__ */ Ha(e, t);
}
// studio-src/chat-settings-schemas.ts
var gc = X({
	max_image_bytes: J().optional(),
	max_audio_bytes: J().optional(),
	max_video_bytes: J().optional(),
	max_document_bytes: J().optional(),
	image_mime_allowlist: Y(K()).optional(),
	audio_mime_allowlist: Y(K()).optional(),
	video_mime_allowlist: Y(K()).optional(),
	document_mime_allowlist: Y(K()).optional(),
	document_none_sniff_mime_allowlist: Y(K()).optional()
}), _c = X({
	page_title: K().optional(),
	session_ttl_seconds: J().optional(),
	transcript_ttl_seconds: J().optional(),
	transcript_max_entries: J().optional(),
	max_answer_retries: J().optional(),
	max_attachments_per_message: J().optional(),
	media: gc.optional()
}), vc = X({ status: Ks("cleared") }), yc = "A larger file is refused.", bc = "Accepted MIME types, one per line. Replaces the whole list.", xc = [{
	title: "Chat",
	members: [
		{
			name: "page_title",
			label: "Page title",
			description: "Title of the chat page, shown to visitors.",
			control: "text"
		},
		{
			name: "session_ttl_seconds",
			label: "Session life (seconds)",
			description: "How long a visitor's session lives; renewed each time the visitor comes back.",
			control: "number"
		},
		{
			name: "transcript_ttl_seconds",
			label: "Transcript life (seconds)",
			description: "How long a transcript lives after its last new entry.",
			control: "number"
		},
		{
			name: "transcript_max_entries",
			label: "Transcript entries",
			description: "Most entries the replay transcript keeps; older ones are dropped.",
			control: "number"
		},
		{
			name: "max_answer_retries",
			label: "Answer retries",
			description: "Times a visitor may answer one question again after an answer was refused, failed or lost.",
			control: "number"
		}
	]
}, {
	title: "Attachments",
	members: [
		{
			name: "max_attachments_per_message",
			label: "Attachments per message",
			description: "Most attachments one visitor message may carry.",
			control: "number"
		},
		{
			media: !0,
			name: "max_image_bytes",
			label: "Largest image (bytes)",
			description: yc,
			control: "number"
		},
		{
			media: !0,
			name: "max_audio_bytes",
			label: "Largest audio file (bytes)",
			description: yc,
			control: "number"
		},
		{
			media: !0,
			name: "max_video_bytes",
			label: "Largest video (bytes)",
			description: yc,
			control: "number"
		},
		{
			media: !0,
			name: "max_document_bytes",
			label: "Largest document (bytes)",
			description: yc,
			control: "number"
		},
		{
			media: !0,
			name: "image_mime_allowlist",
			label: "Image types",
			description: `${bc} Never add active content such as SVG.`,
			control: "list"
		},
		{
			media: !0,
			name: "audio_mime_allowlist",
			label: "Audio types",
			description: bc,
			control: "list"
		},
		{
			media: !0,
			name: "video_mime_allowlist",
			label: "Video types",
			description: bc,
			control: "list"
		},
		{
			media: !0,
			name: "document_mime_allowlist",
			label: "Document types",
			description: `${bc} Never add active content such as HTML or XML.`,
			control: "list"
		},
		{
			media: !0,
			name: "document_none_sniff_mime_allowlist",
			label: "Document types accepted unidentified",
			description: "Accepted even when the content cannot identify the type, such as plain text. Each must also be on the document list.",
			control: "list"
		}
	]
}];
// studio-src/door-refusals.ts
function Sc(e, t) {
	return e instanceof Error && e.name === "ApiError" && e.status === t;
}
async function Cc(e) {
	try {
		return await e;
	} catch (e) {
		if (Sc(e, 404)) return null;
		throw e;
	}
}
var wc = "invalid request body: ";
function Tc(e, t) {
	if (!Sc(e, 422) || !e.message.startsWith(wc)) return null;
	let n = e.message.slice(22), r = [...n.matchAll(/(?:^|; )([a-z_]+(?:\.[a-z_]+)*): /g)].map((e) => ({
		path: e[1] ?? "",
		at: e.index,
		reasonAt: e.index + e[0].length
	}));
	if (r[0]?.at !== 0 || r.some(({ path: e }) => !t.has(e))) return null;
	let i = {};
	return r.forEach(({ path: e, reasonAt: t }, a) => {
		i[e] = n.slice(t, r[a + 1]?.at);
	}), i;
}
// studio-src/chat-settings-client.ts
function Ec(e) {
	return `${e}/settings`;
}
function Dc(e, t) {
	return `${Ec(e)}/${encodeURIComponent(t)}`;
}
function Oc(e, t, n, r) {
	return Cc(e(Dc(t, n), _c, { signal: r }));
}
function kc(e, t, n, r) {
	return e(Dc(t, n), _c, {
		method: "PUT",
		body: r
	});
}
function Ac(e, t, n) {
	return e(Dc(t, n), vc, { method: "DELETE" });
}
// studio-src/gate-schemas.ts
var jc = X({
	code_id: K(),
	label: K().nullable(),
	created_at: K(),
	expires_at: K().nullable()
}), Mc = X({
	enabled: Ms(),
	codes: Y(jc)
}), Nc = X({ enabled: Ms() }), Pc = X({
	code: K(),
	code_id: K(),
	expires_at: K().nullable()
}), Fc = X({ status: Ks("revoked") });
// studio-src/gate-client.ts
function Ic(e) {
	return `${e}/gates`;
}
function Lc(e, t) {
	return `${Ic(e)}/${encodeURIComponent(t)}`;
}
function Rc(e, t, n, r) {
	return e(Lc(t, n), Mc, { signal: r });
}
function zc(e, t, n, r) {
	return e(Lc(t, n), Nc, {
		method: "PUT",
		body: { enabled: r }
	});
}
function Bc(e, t, n, r) {
	return e(`${Lc(t, n)}/codes`, Pc, {
		method: "POST",
		body: {
			label: r.label,
			expires_at: r.expires_at
		}
	});
}
function Vc(e, t, n, r) {
	return e(`${Lc(t, n)}/codes/${encodeURIComponent(r)}`, Fc, { method: "DELETE" });
}
// studio-src/mount-base.ts
var Hc = null;
function Uc(e) {
	Hc = e;
}
function Wc() {
	return Hc;
}
// studio-src/keys.ts
function Gc(e) {
	return [
		"channel-web",
		"entry-gate",
		e
	];
}
function Kc(e) {
	return [
		"channel-web",
		"settings",
		e
	];
}
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/IsRestoringProvider.js
var qc = b.createContext(!1), Jc = () => b.useContext(qc);
qc.Provider;
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/QueryClientProvider.js
var Yc = b.createContext(void 0), Xc = (e) => {
	let t = b.useContext(Yc);
	if (e) return e;
	if (!t) throw Error("No QueryClient set, use QueryClientProvider to set one");
	return t;
}, Zc = ({ client: e, children: t }) => (b.useEffect(() => (e.mount(), () => {
	e.unmount();
}), [e]), /* @__PURE__ */ S(Yc.Provider, {
	value: e,
	children: t
}));
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/QueryErrorResetBoundary.js
function Qc() {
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
var $c = b.createContext(Qc()), el = () => b.useContext($c), tl = class {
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
}, nl = new class extends tl {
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
}(), rl = {
	setTimeout: (e, t) => setTimeout(e, t),
	clearTimeout: (e) => clearTimeout(e),
	setInterval: (e, t) => setInterval(e, t),
	clearInterval: (e) => clearInterval(e)
}, il = new class {
	#e = rl;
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
function al(e) {
	setTimeout(e, 0);
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/utils.js
var ol = typeof window > "u" || "Deno" in globalThis;
function Z() {}
function sl(e, t) {
	return typeof e == "function" ? e(t) : e;
}
function cl(e) {
	return typeof e == "number" && e >= 0 && e !== 1e400;
}
function ll(e, t) {
	return Math.max(e + (t || 0) - Date.now(), 0);
}
function Q(e, t) {
	return typeof e == "function" ? e(t) : e;
}
function ul(e, t) {
	let { type: n = "all", exact: r, fetchStatus: i, predicate: a, queryKey: o, stale: s } = e;
	if (o) {
		if (r) {
			if (t.queryHash !== fl(o, t.options)) return !1;
		} else if (!ml(t.queryKey, o)) return !1;
	}
	if (n !== "all") {
		let e = t.isActive();
		if (n === "active" && !e || n === "inactive" && e) return !1;
	}
	return !(typeof s == "boolean" && t.isStale() !== s || i && i !== t.state.fetchStatus || a && !a(t));
}
function dl(e, t) {
	let { exact: n, status: r, predicate: i, mutationKey: a } = e;
	if (a) {
		if (!t.options.mutationKey) return !1;
		if (n) {
			if (pl(t.options.mutationKey) !== pl(a)) return !1;
		} else if (!ml(t.options.mutationKey, a)) return !1;
	}
	return !(r && t.state.status !== r || i && !i(t));
}
function fl(e, t) {
	return (t?.queryKeyHashFn || pl)(e);
}
function pl(e) {
	return JSON.stringify(e, (e, t) => yl(t) ? Object.keys(t).sort().reduce((e, n) => (e[n] = t[n], e), {}) : t);
}
function ml(e, t) {
	if (e === t) return !0;
	if (typeof e != typeof t) return !1;
	if (e && t && typeof e == "object" && typeof t == "object") {
		if (Array.isArray(e) !== Array.isArray(t)) return !1;
		if (Array.isArray(e) && Array.isArray(t)) {
			if (t.length > e.length) return !1;
			for (let n = 0; n < t.length; n++) if (!ml(e[n], t[n])) return !1;
			return !0;
		}
		let n = Object.keys(t);
		for (let r of n) if (!ml(e[r], t[r])) return !1;
		return !0;
	}
	return !1;
}
var hl = Object.prototype.hasOwnProperty;
function gl(e, t, n = 0) {
	if (e === t) return e;
	if (n > 500) return t;
	let r = vl(e) && vl(t);
	if (!r && !(yl(e) && yl(t))) return t;
	let i = (r ? e : Object.keys(e)).length, a = r ? t : Object.keys(t), o = a.length, s = r ? Array(o) : {}, c = 0;
	for (let l = 0; l < o; l++) {
		let o = r ? l : a[l], u = e[o], d = t[o];
		if (u === d) {
			s[o] = u, (r ? l < i : hl.call(e, o)) && c++;
			continue;
		}
		if (u === null || d === null || typeof u != "object" || typeof d != "object") {
			s[o] = d;
			continue;
		}
		let f = gl(u, d, n + 1);
		s[o] = f, f === u && c++;
	}
	return i === o && c === i ? e : s;
}
function _l(e, t) {
	if (!t || Object.keys(e).length !== Object.keys(t).length) return !1;
	for (let n of Object.keys(e)) if (!hl.call(t, n) || e[n] !== t[n]) return !1;
	return !0;
}
function vl(e) {
	return Array.isArray(e) && e.length === Object.keys(e).length;
}
function yl(e) {
	if (!bl(e)) return !1;
	let t = Object.getPrototypeOf(e), n = t?.constructor;
	if (n === void 0) return !0;
	if (typeof n != "function") return !1;
	let r = n.prototype;
	return !(!bl(r) || !r.hasOwnProperty("isPrototypeOf") || t !== Object.prototype);
}
function bl(e) {
	return Object.prototype.toString.call(e) === "[object Object]";
}
function xl(e) {
	return new Promise((t) => {
		il.setTimeout(t, e);
	});
}
function Sl(e, t, n) {
	return typeof n.structuralSharing == "function" ? n.structuralSharing(e, t) : n.structuralSharing === !1 ? t : gl(e, t);
}
function Cl(e, t, n, r) {
	let i = r ? [t, ...e] : [...e, t];
	return n && i.length > n ? r ? i.slice(0, n) : i.slice(-n) : i;
}
var wl = Symbol();
function Tl(e, t) {
	return !e.queryFn && t?.initialPromise ? () => t.initialPromise : !e.queryFn || e.queryFn === wl ? () => Promise.reject(/* @__PURE__ */ Error(`Missing queryFn: '${e.queryHash}'`)) : e.queryFn;
}
function El(e, t) {
	return typeof e == "function" ? e(...t) : !!e;
}
var Dl = Symbol();
function Ol(e, t, n, r) {
	let i = !1, a;
	return Object.defineProperties(e, {
		[Dl]: { value: r },
		signal: {
			enumerable: !0,
			get: () => (a ??= t(), i || (i = !0, a.aborted ? n() : a.addEventListener("abort", n, { once: !0 })), a)
		}
	}), e;
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/environmentManager.js
var kl = () => ol, Al = () => kl();
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/infiniteQueryBehavior.js
function jl(e) {
	return { onFetch: (t, n) => {
		let r = t.options, i = t.fetchOptions?.meta?.fetchMore?.direction, a = t.state.data?.pages || [], o = t.state.data?.pageParams || [], s = {
			pages: [],
			pageParams: []
		}, c = 0, l = async () => {
			let n = !1, l = t, u = (e) => {
				Ol(e, () => t.signal, () => n = !0, l[Dl]);
			}, d = Tl(t.options, t.fetchOptions), f = async (e, r, i) => {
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
					pages: Cl(e.pages, o, s, i),
					pageParams: Cl(e.pageParams, r, s, i)
				};
			};
			if (i && a.length) {
				let e = i === "backward", t = e ? Nl : Ml, n = {
					pages: a,
					pageParams: o
				};
				s = await f(n, t(r, n), e);
			} else {
				let t = e ?? a.length;
				do {
					let e = c === 0 ? o[0] === void 0 ? r.initialPageParam : o[0] : Ml(r, s);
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
function Ml(e, { pages: t, pageParams: n }) {
	let r = t.length - 1;
	return t.length > 0 ? e.getNextPageParam(t[r], t, n[r], n) : void 0;
}
function Nl(e, { pages: t, pageParams: n }) {
	return t.length > 0 ? e.getPreviousPageParam?.(t[0], t, n[0], n) : void 0;
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/notifyManager.js
var Pl = al;
function Fl() {
	let e = [], t = 0, n = (e) => {
		e();
	}, r = (e) => {
		e();
	}, i = Pl, a = (r) => {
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
var $ = Fl(), Il = class {
	#e;
	destroy() {
		this.clearGcTimeout();
	}
	scheduleGc() {
		this.clearGcTimeout(), cl(this.gcTime) && (this.#e = il.setTimeout(() => {
			this.optionalRemove();
		}, this.gcTime));
	}
	updateGcTime(e) {
		this.gcTime = Math.max(this.gcTime || 0, e ?? (Al() ? 1e400 : 3e5));
	}
	clearGcTimeout() {
		this.#e !== void 0 && (il.clearTimeout(this.#e), this.#e = void 0);
	}
}, Ll = new class extends tl {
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
function Rl(e) {
	return Math.min(1e3 * 2 ** e, 3e4);
}
function zl(e) {
	return (e ?? "online") !== "online" || Ll.isOnline();
}
var Bl = class extends Error {
	constructor(e) {
		super("CancelledError"), this.revert = e?.revert, this.silent = e?.silent;
	}
};
function Vl(e) {
	let t = !1, n = 0, r, i = "pending", a, o, s = new Promise((e, t) => {
		a = e, o = t;
	});
	s.catch(Z);
	let c = () => i !== "pending", l = (t) => {
		if (!c()) {
			let n = new Bl(t);
			h(n), e.onCancel?.(n);
		}
	}, u = () => {
		t = !0;
	}, d = () => {
		t = !1;
	}, f = () => nl.isFocused() && (e.networkMode === "always" || Ll.isOnline()) && e.canRun(), p = () => zl(e.networkMode) && e.canRun(), m = (e) => {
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
			let i = e.retry ?? (Al() ? 0 : 3), a = e.retryDelay ?? Rl, o = typeof a == "function" ? a(n, r) : a, s = i === !0 || typeof i == "number" && n < i || typeof i == "function" && i(n, r);
			t || !s ? h(r) : (n++, e.onFail?.(n, r), xl(o).then(() => c() || f() ? void 0 : g(f)).then(() => {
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
var Hl = class extends Il {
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
		super(), this.#c = !1, this.#s = e.defaultOptions, this.setOptions(e.options), this.observers = [], this.#i = e.client, this.#r = this.#i.getQueryCache(), this.queryKey = e.queryKey, this.queryHash = e.queryHash, this.#t = Gl(this.options), this.state = e.state ?? this.#t, this.scheduleGc();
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
			let e = Gl(this.options);
			e.data !== void 0 && (this.setState(Wl(e.data, e.dataUpdatedAt)), this.#t = e);
		}
	}
	optionalRemove() {
		!this.observers.length && this.state.fetchStatus === "idle" && this.#r.remove(this);
	}
	setData(e, t) {
		let n = Sl(this.state.data, e, this.options);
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
		return this.#a?.cancel(e), t ? t.then(Z).catch(Z) : Promise.resolve();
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
		return this.observers.some((e) => Q(e.options.enabled, this) !== !1);
	}
	isDisabled() {
		return this.getObserversCount() > 0 ? !this.isActive() : this.options.queryFn === wl || !this.isFetched();
	}
	isFetched() {
		return this.state.dataUpdateCount + this.state.errorUpdateCount > 0;
	}
	isStatic() {
		return this.state.data !== void 0 && this.getObserversCount() > 0 && this.observers.some((e) => Q(e.options.staleTime, this) === "static");
	}
	isStale() {
		return this.getObserversCount() > 0 ? this.observers.some((e) => e.getCurrentResult().isStale) : this.state.data === void 0 || this.state.isInvalidated;
	}
	isStaleByTime(e = 0) {
		return this.state.data === void 0 ? !0 : e === "static" ? !1 : this.state.isInvalidated ? !0 : !ll(this.state.dataUpdatedAt, e);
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
				[Dl]: {
					value: n.signal,
					enumerable: !0
				},
				signal: {
					enumerable: !0,
					get: () => (this.#c = !0, n.signal)
				}
			});
		}, i = () => {
			let e = Tl(this.options, t), n = (() => {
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
		(this.#e === "infinite" ? jl(this.options.pages) : this.options.behavior)?.onFetch(a, this), this.#n = this.state, (this.state.fetchStatus === "idle" || this.state.fetchMeta !== a.fetchOptions?.meta) && this.#u({
			type: "fetch",
			meta: a.fetchOptions?.meta
		});
		let o = this.#a = Vl({
			initialPromise: t?.initialPromise,
			fn: a.fetchFn,
			onCancel: (e) => {
				e instanceof Bl && e.revert && this.setState({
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
				if (e instanceof Bl) {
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
					...Ul(t.data, this.options),
					fetchMeta: e.meta ?? null
				};
				case "success": {
					let n = {
						...t,
						...Wl(e.data, e.dataUpdatedAt),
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
		this.state = t(this.state), $.batch(() => {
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
function Ul(e, t) {
	return {
		fetchFailureCount: 0,
		fetchFailureReason: null,
		fetchStatus: zl(t.networkMode) ? "fetching" : "paused",
		...e === void 0 && {
			error: null,
			status: "pending"
		}
	};
}
function Wl(e, t) {
	return {
		data: e,
		dataUpdatedAt: t ?? Date.now(),
		error: null,
		isInvalidated: !1,
		status: "success"
	};
}
function Gl(e) {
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
var Kl = class extends tl {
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
		this.listeners.size === 1 && (this.#t.addObserver(this), Jl(this.#t, this.options) ? this.#m() : this.updateResult(), this.#y());
	}
	onUnsubscribe() {
		this.hasListeners() || this.destroy();
	}
	shouldFetchOnReconnect() {
		return Yl(this.#t, this.options, this.options.refetchOnReconnect);
	}
	shouldFetchOnWindowFocus() {
		return Yl(this.#t, this.options, this.options.refetchOnWindowFocus);
	}
	destroy() {
		this.listeners = /* @__PURE__ */ new Set(), this.#b(), this.#x(), this.#t.removeObserver(this);
	}
	setOptions(e) {
		let t = this.options, n = this.#t;
		if (this.options = this.#e.defaultQueryOptions(e), this.options.enabled !== void 0 && typeof this.options.enabled != "boolean" && typeof this.options.enabled != "function" && typeof Q(this.options.enabled, this.#t) != "boolean") throw Error("Expected enabled to be a boolean or a callback that returns a boolean");
		this.#S(), this.#t.setOptions(this.options), t._defaulted && !_l(this.options, t) && this.#e.getQueryCache().notify({
			type: "observerOptionsUpdated",
			query: this.#t,
			observer: this
		});
		let r = this.hasListeners();
		r && Xl(this.#t, n, this.options, t) && this.#m(), this.updateResult(), r && (this.#t !== n || Q(this.options.enabled, this.#t) !== Q(t.enabled, this.#t) || Q(this.options.staleTime, this.#t) !== Q(t.staleTime, this.#t)) && this.#g();
		let i = this.#_();
		r && (this.#t !== n || Q(this.options.enabled, this.#t) !== Q(t.enabled, this.#t) || i !== this.#f) && this.#v(i);
	}
	getOptimisticResult(e) {
		let t = this.#e.getQueryCache().build(this.#e, e), n = this.createResult(t, e);
		return _l(this.getCurrentResult(), n) || (this.#r = n, this.#i = e), n;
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
		return e?.throwOnError || (t = t.catch(Z)), t;
	}
	#h(e) {
		return !Al() && Q(this.options.enabled, this.#t) !== !1 && cl(e);
	}
	#g() {
		this.#b();
		let e = Q(this.options.staleTime, this.#t);
		if (this.#r.isStale || !this.#h(e)) return;
		let t = ll(this.#r.dataUpdatedAt, e) + 1;
		this.#u = il.setTimeout(() => {
			this.#r.isStale || this.updateResult();
		}, t);
	}
	#_() {
		return Q(this.options.refetchInterval, this.#t) ?? !1;
	}
	#v(e) {
		this.#x(), this.#f = e, this.#f !== 0 && this.#h(this.#f) && (this.#d = il.setInterval(() => {
			(this.options.refetchIntervalInBackground || nl.isFocused()) && this.#m();
		}, this.#f));
	}
	#y() {
		this.#g(), this.#v(this.#_());
	}
	#b() {
		this.#u !== void 0 && (il.clearTimeout(this.#u), this.#u = void 0);
	}
	#x() {
		this.#d !== void 0 && (il.clearInterval(this.#d), this.#d = void 0);
	}
	createResult(e, t) {
		let n = this.#t, r = this.options, i = this.#r, a = this.#i, o = e === n ? this.#n : e.state, { state: s } = e, c = { ...s }, l = !1, u;
		if (t._optimisticResults) {
			let i = this.hasListeners(), a = !i && Jl(e, t), o = i && Xl(e, n, t, r);
			(a || o) && (c = {
				...c,
				...Ul(s.data, e.options)
			}), t._optimisticResults === "isRestoring" && (c.fetchStatus = "idle");
		}
		let { error: d, errorUpdatedAt: f, status: p } = c;
		u = c.data;
		let m = !1;
		if (t.placeholderData !== void 0 && u === void 0 && p === "pending") {
			let e, n = i?.isPlaceholderData && t.placeholderData === a?.placeholderData;
			n ? (e = i.data, m = !0) : e = typeof t.placeholderData == "function" ? t.placeholderData(this.#l?.state.data, this.#l) : t.placeholderData, (n || e !== void 0) && (p = "success", u = Sl(t.select && !m ? this.#s : i?.data, e, t), l = !0);
		}
		if (t.select && u !== void 0 && !m) {
			if (u === this.#s && t.select === this.#o) u = this.#c;
			else try {
				this.#o = t.select, this.#s = u, u = t.select(u), u = Sl(i?.data, u, t), this.#c = u, this.#a = null;
			} catch (e) {
				this.#a = e;
			}
		} else u === void 0 && (this.#s = void 0, this.#a = null);
		this.#a && (d = this.#a, u = this.#c, f = i?.error === d ? i.errorUpdatedAt : Date.now(), p = "error", l = !1);
		let h = c.fetchStatus === "fetching", g = p === "pending", _ = p === "error", v = g && h, y = u !== void 0;
		return {
			status: p,
			fetchStatus: c.fetchStatus,
			isPending: g,
			isSuccess: p === "success",
			isError: _,
			isInitialLoading: v,
			isLoading: v,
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
			isLoadingError: _ && !y,
			isPaused: c.fetchStatus === "paused",
			isPlaceholderData: l,
			isRefetchError: _ && y,
			isStale: Zl(e, t),
			refetch: this.refetch,
			isEnabled: Q(t.enabled, e) !== !1
		};
	}
	updateResult() {
		let e = this.#r, t = this.createResult(this.#t, this.options);
		if (this.#i = this.options, this.#t.state.data !== void 0 && (this.#l = this.#t), _l(t, e)) return;
		this.#r = t;
		let n = (() => {
			if (!e) return !0;
			let { notifyOnChangeProps: t } = this.options, n = typeof t == "function" ? t() : t;
			if (n === "all" || !n && !this.#p.size || this.options.throwOnError && this.#r.error !== e.error) return !0;
			for (let t of n ?? this.#p) if (this.#r[t] !== e[t]) return !0;
			return !1;
		})();
		$.batch(() => {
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
function ql(e, t) {
	return Q(t.enabled, e) !== !1 && e.state.data === void 0 && (e.state.status !== "error" || Q(t.retryOnMount, e) !== !1);
}
function Jl(e, t) {
	return ql(e, t) || e.state.data !== void 0 && Yl(e, t, t.refetchOnMount);
}
function Yl(e, t, n) {
	if (Q(t.enabled, e) !== !1 && Q(t.staleTime, e) !== "static") {
		let r = Q(n, e);
		return r === "always" || r !== !1 && Zl(e, t);
	}
	return !1;
}
function Xl(e, t, n, r) {
	return (e !== t || Q(r.enabled, e) === !1) && (!n.suspense || e.state.status !== "error") && Zl(e, n);
}
function Zl(e, t) {
	return Q(t.enabled, e) !== !1 && e.isStaleByTime(Q(t.staleTime, e));
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/mutation.js
var Ql = class extends Il {
	#e;
	#t;
	#n;
	#r;
	constructor(e) {
		super(), this.#e = e.client, this.mutationId = e.mutationId, this.#n = e.mutationCache, this.#t = [], this.state = e.state || $l(), this.setOptions(e.options), this.scheduleGc();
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
		}, r = this.#r = Vl({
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
		this.state = t(this.state), $.batch(() => {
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
function $l() {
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
var eu = class extends tl {
	#e;
	#t;
	#n;
	constructor(e = {}) {
		super(), this.config = e, this.#e = /* @__PURE__ */ new Set(), this.#t = /* @__PURE__ */ new Map(), this.#n = 0;
	}
	build(e, t, n) {
		let r = new Ql({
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
		let t = tu(e);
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
			let t = tu(e);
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
		let t = tu(e);
		if (typeof t == "string") {
			let n = this.#t.get(t)?.find((e) => e.state.status === "pending");
			return !n || n === e;
		}
		return !0;
	}
	runNext(e) {
		let t = tu(e);
		return typeof t == "string" ? (this.#t.get(t)?.find((t) => t !== e && t.state.isPaused))?.continue() ?? Promise.resolve() : Promise.resolve();
	}
	clear() {
		$.batch(() => {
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
		return this.getAll().find((e) => dl(t, e));
	}
	findAll(e = {}) {
		return this.getAll().filter((t) => dl(e, t));
	}
	notify(e) {
		$.batch(() => {
			this.listeners.forEach((t) => {
				t(e);
			});
		});
	}
	resumePausedMutations() {
		let e = this.getAll().filter((e) => e.state.isPaused);
		return $.batch(() => Promise.all(e.map((e) => e.continue().catch(Z))));
	}
};
function tu(e) {
	return e.options.scope?.id;
}
// node_modules/.pnpm/@tanstack+query-core@5.108.7/node_modules/@tanstack/query-core/build/modern/mutationObserver.js
var nu = class extends tl {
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
		this.options = this.#e.defaultMutationOptions(e), t && !_l(this.options, t) && this.#e.getMutationCache().notify({
			type: "observerOptionsUpdated",
			mutation: this.#n,
			observer: this
		}), t?.mutationKey && this.options.mutationKey && pl(t.mutationKey) !== pl(this.options.mutationKey) ? this.reset() : this.#n?.state.status === "pending" && this.#n.setOptions(this.options);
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
		let e = this.#n?.state ?? $l();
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
		$.batch(() => {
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
}, ru = class extends tl {
	#e;
	constructor(e = {}) {
		super(), this.config = e, this.#e = /* @__PURE__ */ new Map();
	}
	build(e, t, n) {
		let r = t.queryKey, i = t.queryHash ?? fl(r, t), a = this.get(i);
		return a || (a = new Hl({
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
		$.batch(() => {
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
		return this.getAll().find((e) => ul(t, e));
	}
	findAll(e = {}) {
		let t = this.getAll();
		return Object.keys(e).length > 0 ? t.filter((t) => ul(e, t)) : t;
	}
	notify(e) {
		$.batch(() => {
			this.listeners.forEach((t) => {
				t(e);
			});
		});
	}
	onFocus() {
		$.batch(() => {
			this.getAll().forEach((e) => {
				e.onFocus();
			});
		});
	}
	onOnline() {
		$.batch(() => {
			this.getAll().forEach((e) => {
				e.onOnline();
			});
		});
	}
}, iu = class {
	#e;
	#t;
	#n;
	#r;
	#i;
	#a;
	#o;
	#s;
	constructor(e = {}) {
		this.#e = e.queryCache || new ru(), this.#t = e.mutationCache || new eu(), this.#n = e.defaultOptions || {}, this.#r = /* @__PURE__ */ new Map(), this.#i = /* @__PURE__ */ new Map(), this.#a = 0;
	}
	mount() {
		this.#a++, this.#a === 1 && (this.#o = nl.subscribe(async (e) => {
			e && (await this.resumePausedMutations(), this.#e.onFocus());
		}), this.#s = Ll.subscribe(async (e) => {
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
		return r === void 0 ? this.fetchQuery(e) : (e.revalidateIfStale && n.isStaleByTime(Q(t.staleTime, n)) && this.prefetchQuery(t), Promise.resolve(r));
	}
	getQueriesData(e) {
		return this.#e.findAll(e).map(({ queryKey: e, state: t }) => [e, t.data]);
	}
	setQueryData(e, t, n) {
		let r = this.defaultQueryOptions({ queryKey: e }), i = sl(t, this.#e.get(r.queryHash)?.state.data);
		if (i !== void 0) return this.#e.build(this, r).setData(i, {
			...n,
			manual: !0
		});
	}
	setQueriesData(e, t, n) {
		return $.batch(() => this.#e.findAll(e).map(({ queryKey: e }) => [e, this.setQueryData(e, t, n)]));
	}
	getQueryState(e) {
		let t = this.defaultQueryOptions({ queryKey: e });
		return this.#e.get(t.queryHash)?.state;
	}
	removeQueries(e) {
		let t = this.#e;
		$.batch(() => {
			t.findAll(e).forEach((e) => {
				t.remove(e);
			});
		});
	}
	resetQueries(e, t) {
		let n = this.#e;
		return $.batch(() => {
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
		}, r = $.batch(() => this.#e.findAll(e).map((e) => e.cancel(n)));
		return Promise.all(r).then(Z).catch(Z);
	}
	invalidateQueries(e, t = {}) {
		return $.batch(() => (this.#e.findAll(e).forEach((e) => {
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
		}, r = $.batch(() => this.#e.findAll(e).filter((e) => !e.isDisabled() && !e.isStatic()).map((e) => {
			let t = e.fetch(void 0, n), r = e.state.fetchStatus === "paused";
			return (!n.throwOnError || r) && (t = t.catch(Z)), r ? Promise.resolve() : t;
		}));
		return Promise.all(r).then(Z);
	}
	async query(e) {
		let t = this.defaultQueryOptions(e);
		t.retry === void 0 && (t.retry = !1);
		let n = this.#e.build(this, t), r = n.isStaleByTime(Q(t.staleTime, n)) ? await n.fetch(t) : n.state.data, i = t.select;
		return i ? i(r) : r;
	}
	fetchQuery(e) {
		let t = this.defaultQueryOptions(e);
		t.retry === void 0 && (t.retry = !1);
		let n = this.#e.build(this, t);
		return n.isStaleByTime(Q(t.staleTime, n)) ? n.fetch(t) : Promise.resolve(n.state.data);
	}
	prefetchQuery(e) {
		return this.fetchQuery(e).then(Z).catch(Z);
	}
	infiniteQuery(e) {
		return e._type = "infinite", this.query(e);
	}
	fetchInfiniteQuery(e) {
		return e._type = "infinite", this.fetchQuery(e);
	}
	prefetchInfiniteQuery(e) {
		return this.fetchInfiniteQuery(e).then(Z).catch(Z);
	}
	ensureInfiniteQueryData(e) {
		return e._type = "infinite", this.ensureQueryData(e);
	}
	resumePausedMutations() {
		return Ll.isOnline() ? this.#t.resumePausedMutations() : Promise.resolve();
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
		this.#r.set(pl(e), {
			queryKey: e,
			defaultOptions: t
		});
	}
	getQueryDefaults(e) {
		let t = [...this.#r.values()], n = {};
		return t.forEach((t) => {
			ml(e, t.queryKey) && Object.assign(n, t.defaultOptions);
		}), n;
	}
	setMutationDefaults(e, t) {
		this.#i.set(pl(e), {
			mutationKey: e,
			defaultOptions: t
		});
	}
	getMutationDefaults(e) {
		let t = [...this.#i.values()], n = {};
		return t.forEach((t) => {
			ml(e, t.mutationKey) && Object.assign(n, t.defaultOptions);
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
		return t.queryHash ||= fl(t.queryKey, t), t.refetchOnReconnect === void 0 && (t.refetchOnReconnect = t.networkMode !== "always"), t.throwOnError === void 0 && (t.throwOnError = !!t.suspense), !t.networkMode && t.persister && (t.networkMode = "offlineFirst"), t.queryFn === wl && (t.enabled = !1), t;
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
}, au = (e, t, n) => {
	let r = n?.state.status === "error" && typeof e.throwOnError == "function" ? El(e.throwOnError, [n.state.error, n]) : e.throwOnError;
	(e.suspense || r) && (t.isReset() || (e.retryOnMount = !1));
}, ou = (e) => {
	b.useEffect(() => {
		e.clearReset();
	}, [e]);
}, su = ({ result: e, errorResetBoundary: t, throwOnError: n, query: r, suspense: i }) => e.isError && !t.isReset() && !e.isFetching && r && (i && e.data === void 0 || El(n, [e.error, r])), cu = (e) => {
	if (e.suspense) {
		let t = 1e3, n = (e) => e === "static" ? e : Math.max(e ?? t, t), r = e.staleTime;
		e.staleTime = typeof r == "function" ? (...e) => n(r(...e)) : n(r), typeof e.gcTime == "number" && (e.gcTime = Math.max(e.gcTime, t));
	}
}, lu = (e, t) => e?.suspense && t.isPending, uu = (e, t, n) => t.fetchOptimistic(e).catch(() => {
	n.clearReset();
});
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/useBaseQuery.js
function du(e, t, n) {
	let r = Jc(), i = el(), a = Xc(n), o = a.defaultQueryOptions(e), s = a.getQueryCache().get(o.queryHash), c = e.subscribed !== !1;
	o._optimisticResults = r ? "isRestoring" : c ? "optimistic" : void 0, cu(o), au(o, i, s), ou(i);
	let [l] = b.useState(() => new t(a, o)), u = l.getOptimisticResult(o);
	b.useEffect(() => {
		l.setOptions(o);
	}, [o, l]);
	let d = !r && c;
	if (b.useSyncExternalStore(b.useCallback((e) => {
		let t = d ? l.subscribe($.batchCalls(e)) : Z;
		return l.updateResult(), t;
	}, [l, d]), () => l.getCurrentResult(), () => l.getCurrentResult()), lu(o, u)) throw uu(o, l, i);
	if (su({
		result: u,
		errorResetBoundary: i,
		throwOnError: o.throwOnError,
		query: s,
		suspense: o.suspense
	})) throw u.error;
	return o.notifyOnChangeProps ? u : l.trackResult(u);
}
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/useQuery.js
function fu(e, t) {
	return du(e, Kl, t);
}
// node_modules/.pnpm/@tanstack+react-query@5.108.7_@types+react@19.3.4_react@19.3.1/node_modules/@tanstack/react-query/build/modern/useMutation.js
function pu(e, t) {
	let n = Xc(t), [r] = b.useState(() => new nu(n, e));
	b.useEffect(() => {
		r.setOptions(e);
	}, [r, e]);
	let i = b.useSyncExternalStore(b.useCallback((e) => r.subscribe($.batchCalls(e)), [r]), () => r.getCurrentResult(), () => r.getCurrentResult()), a = b.useCallback((...e) => {
		r.mutate(e[0], e[1]).catch(Z);
	}, [r]);
	if (i.error && El(r.options.throwOnError, [i.error])) throw i.error;
	return {
		...i,
		mutate: a,
		mutateAsync: i.mutate
	};
}
// studio-src/query-client.ts
function mu() {
	return new iu({ defaultOptions: {
		queries: { retry: !1 },
		mutations: { retry: !1 }
	} });
}
// studio-src/RouteSection.tsx
var hu = {
	display: "flex",
	alignItems: "center",
	justifyContent: "space-between",
	gap: "var(--tai-space-3)",
	margin: "0 0 var(--tai-space-4)"
}, gu = {
	margin: 0,
	fontSize: "var(--tai-text-lg)"
};
function _u({ title: e, action: n, children: r }) {
	return /* @__PURE__ */ C(t, { children: [/* @__PURE__ */ C("div", {
		style: hu,
		children: [/* @__PURE__ */ S("h2", {
			style: gu,
			children: e
		}), n]
	}), r] });
}
function vu({ title: e, unavailable: t, children: n }) {
	let r = Wc(), [i] = x(mu);
	return r === null ? /* @__PURE__ */ S(_u, {
		title: e,
		children: /* @__PURE__ */ S(o, {
			title: `${e} unavailable`,
			description: t
		})
	}) : /* @__PURE__ */ S(Zc, {
		client: i,
		children: n(r)
	});
}
// studio-src/RouteRecordPanel.tsx
var yu = {
	display: "flex",
	flexWrap: "wrap",
	alignItems: "center",
	gap: "var(--tai-space-3)"
}, bu = {
	margin: 0,
	fontSize: "var(--tai-text-md)"
}, xu = {
	margin: 0,
	color: "var(--tai-color-text-muted)"
};
function Su({ children: e }) {
	return /* @__PURE__ */ S("p", {
		style: xu,
		children: e
	});
}
function Cu({ children: e }) {
	return /* @__PURE__ */ S("h3", {
		style: bu,
		children: e
	});
}
function wu({ record: e, identity: t }) {
	return /* @__PURE__ */ S(vu, {
		title: e.title,
		unavailable: e.unavailable,
		children: (n) => /* @__PURE__ */ S(Tu, {
			record: e,
			base: n,
			identity: t
		})
	});
}
function Tu({ record: e, base: t, identity: n }) {
	let r = ae(), i = fu({
		queryKey: e.queryKey(n),
		queryFn: ({ signal: i }) => e.read(r.request, t, n, i)
	}), a;
	return a = i.isPending ? /* @__PURE__ */ S(f, { height: 240 }) : i.isError ? /* @__PURE__ */ S(s, {
		message: re(i.error),
		onRetry: () => void i.refetch()
	}) : /* @__PURE__ */ S(Eu, {
		record: e,
		base: t,
		identity: n,
		stored: i.data
	}), /* @__PURE__ */ S(_u, {
		title: e.title,
		children: a
	});
}
function Eu({ record: t, base: n, identity: i, stored: a }) {
	let o = ae(), c = Xc(), u = oe(`${t.prefix(n)}/{identity}`, "PUT"), d = oe(`${t.prefix(n)}/{identity}`, "DELETE"), [f, m] = x(() => t.draftsOf(a)), [h, g] = x({}), [_, v] = x(null), [y, ee] = x(0), [te, ne] = x(!1), ie = ce(), se = pu({
		mutationFn: ({ next: e }) => t.replace(o.request, n, i, e),
		onSuccess: (e, { sent: n }) => {
			let r = t.draftsOf(e);
			c.setQueryData(t.queryKey(i), e), m((e) => e === n ? r : e), v(r);
		},
		onError: (e) => {
			let n = Tc(e, t.memberPaths);
			n !== null && g(n);
		}
	}), b = pu({
		mutationFn: () => t.clear(o.request, n, i),
		onSuccess: () => {
			c.setQueryData(t.queryKey(i), null), m(t.draftsOf(null)), ee((e) => e + 1), g({}), v(null), ne(!1);
		}
	}), ue = (e, t) => {
		m((n) => ({
			...n,
			[e]: t
		})), g((t) => {
			if (!(e in t)) return t;
			let { [e]: n, ...r } = t;
			return r;
		});
	}, de = t.recordOf(f), w = t.title.toLowerCase();
	return /* @__PURE__ */ C(p, { children: [
		a === null ? /* @__PURE__ */ S(Su, { children: t.noneStored }) : null,
		/* @__PURE__ */ S(l, {
			value: ie.hold,
			children: /* @__PURE__ */ S(le, { children: t.inputs((e) => ({
				value: f[e] ?? "",
				storedEmpty: f[e] === null,
				error: h[e],
				edit: (t) => {
					ue(e, t);
				}
			})) }, y)
		}),
		se.isError && Tc(se.error, t.memberPaths) === null ? /* @__PURE__ */ S(s, { message: re(se.error) }) : null,
		/* @__PURE__ */ C("div", {
			style: yu,
			children: [
				u ? /* @__PURE__ */ S(e, {
					variant: "primary",
					pending: se.isPending,
					pendingLabel: "Saving",
					disabled: de === null,
					"aria-disabled": !ie.ready,
					onClick: () => {
						de !== null && (g({}), v(null), se.mutate({
							next: de,
							sent: f
						}));
					},
					children: `Save ${w}`
				}) : null,
				a === null || !d ? null : /* @__PURE__ */ S(e, {
					variant: "danger",
					disabled: se.isPending,
					onClick: () => {
						b.reset(), ne(!0);
					},
					children: `Clear ${w}`
				}),
				/* @__PURE__ */ S("span", {
					role: "status",
					children: _ === f && ie.ready ? `${t.title} saved.` : null
				})
			]
		}),
		te ? /* @__PURE__ */ S(r, {
			title: `Clear the ${w}`,
			confirmLabel: `Clear ${w}`,
			pendingLabel: "Clearing",
			confirmVariant: "danger",
			isPending: b.isPending,
			failure: {
				error: b.isError ? b.error : null,
				scope: `clear ${w}`
			},
			onConfirm: () => {
				b.mutate();
			},
			onClose: () => {
				b.reset(), ne(!1);
			},
			children: /* @__PURE__ */ S("p", {
				style: { margin: 0 },
				children: t.clearing
			})
		}) : null
	] });
}
// studio-src/ChatSettingsPanel.tsx
var Du = xc.flatMap(({ members: e }) => e);
function Ou({ media: e, name: t }) {
	return e === !0 ? `media.${t}` : t;
}
function ku(e, t) {
	let n = e.media === !0 ? t?.media?.[e.name] : t?.[e.name];
	return n === void 0 ? "" : Array.isArray(n) ? n.length === 0 ? null : n.join("\n") : String(n);
}
function Au({ control: e }, t) {
	if (t === null) return [];
	if (e === "list") {
		let e = t.split("\n").map((e) => e.trim()).filter((e) => e !== "");
		return e.length === 0 ? void 0 : e;
	}
	if (t !== "") return e === "number" ? Number(t) : t;
}
function ju(e) {
	let t = {}, n = {};
	for (let r of Du) {
		let { [Ou(r)]: i = "" } = e, a = Au(r, i);
		a !== void 0 && ((r.media === !0 ? n : t)[r.name] = a);
	}
	return Object.keys(n).length > 0 && (t.media = n), Object.keys(t).length === 0 ? null : _c.parse(t);
}
function Mu({ description: e }, { storedEmpty: t }) {
	return t ? /* @__PURE__ */ C(ue, { children: [
		e,
		" ",
		/* @__PURE__ */ S("span", {
			style: { display: "block" },
			children: "None accepted"
		})
	] }) : e;
}
function Nu(e, { value: t, edit: n }) {
	let r = {
		value: t,
		onChange: (e) => {
			n(e.target.value);
		}
	};
	return e === "number" ? /* @__PURE__ */ S(u, {
		min: 1,
		step: 1,
		...r
	}) : S(e === "list" ? te : ee, { ...r });
}
var Pu = {
	prefix: Ec,
	queryKey: Kc,
	read: Oc,
	replace: kc,
	clear: Ac,
	memberPaths: new Set(Du.map(Ou)),
	draftsOf: (e) => Object.fromEntries(Du.map((t) => [Ou(t), ku(t, e)])),
	recordOf: ju,
	title: "Settings",
	unavailable: "The web channel's routes are not mounted on this deployment, so a chat's settings cannot be read or changed here. Load the web channel to manage them.",
	noneStored: "No settings of its own are set for this chat, so the installation's values apply.",
	clearing: "This chat will use the installation's values again.",
	inputs: (e) => /* @__PURE__ */ C(ue, { children: [/* @__PURE__ */ S(Su, { children: "A field left empty uses the installation's value." }), xc.map(({ title: t, members: n }) => /* @__PURE__ */ C(le, { children: [/* @__PURE__ */ S(Cu, { children: t }), n.map((t) => {
		let n = Ou(t), r = e(n);
		return /* @__PURE__ */ S(c, {
			label: t.label,
			description: Mu(t, r),
			...r.error === void 0 ? {} : { error: r.error },
			children: Nu(t.control, r)
		}, n);
	})] }, t))] })
};
function Fu({ route: e }) {
	return /* @__PURE__ */ S(wu, {
		record: Pu,
		identity: e.our_identity
	});
}
// studio-src/format.ts
function Iu(e) {
	let t = new Date(e);
	return Number.isNaN(t.getTime()) ? e : t.toLocaleString();
}
// studio-src/EntryCodesTable.tsx
function Lu(e) {
	return e === null ? "Never" : Iu(e);
}
function Ru({ codes: t, onRevoke: n }) {
	return t.length === 0 ? /* @__PURE__ */ S(o, {
		title: "No entry codes",
		description: "Mint a code to hand out — anyone who opens its chat link enters the gated route."
	}) : /* @__PURE__ */ S(d, {
		label: "Entry codes",
		children: /* @__PURE__ */ C(y, { children: [/* @__PURE__ */ S(_, { children: /* @__PURE__ */ C(v, { children: [
			/* @__PURE__ */ S(g, { children: "Label" }),
			/* @__PURE__ */ S(g, { children: "Created" }),
			/* @__PURE__ */ S(g, { children: "Expires" }),
			n === null ? null : /* @__PURE__ */ S(g, { "aria-label": "Actions" })
		] }) }), /* @__PURE__ */ S(m, { children: t.map((t) => /* @__PURE__ */ C(v, { children: [
			/* @__PURE__ */ S(h, { children: t.label ?? "—" }),
			/* @__PURE__ */ S(h, { children: Iu(t.created_at) }),
			/* @__PURE__ */ S(h, { children: Lu(t.expires_at) }),
			n === null ? null : /* @__PURE__ */ S(h, {
				style: { textAlign: "right" },
				children: /* @__PURE__ */ S(e, {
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
function zu(e, t, n, r) {
	return `${(e === "" ? window.location.origin : e).replace(/\/+$/, "")}${t}/chat/${encodeURIComponent(n)}?tai_entry=${encodeURIComponent(r)}`;
}
// studio-src/MintEntryCodeDialog.tsx
var Bu = {
	margin: 0,
	fontSize: "var(--tai-text-sm)",
	color: "var(--tai-color-text-muted)"
}, Vu = {
	display: "flex",
	flexDirection: "column",
	gap: "var(--tai-space-4)"
};
function Hu({ base: t, identity: n, onClose: r }) {
	let o = ae(), l = Xc(), [u, d] = x(""), [f, p] = x(""), [m, h] = x(null), [g, _] = x(null), v = pu({
		mutationFn: (e) => Bc(o.request, t, n, e),
		onSuccess: (e) => {
			_(e), l.invalidateQueries({ queryKey: Gc(n) });
		}
	}), y = g === null ? null : zu(o.baseUrl, t, n, g.code);
	return /* @__PURE__ */ S(a, {
		title: "Mint entry code",
		open: !0,
		dismissable: g === null,
		onOpenChange: (e) => {
			e || r();
		},
		children: g !== null && y !== null ? /* @__PURE__ */ C("div", {
			style: Vu,
			children: [
				/* @__PURE__ */ S(i, {
					value: g.code,
					label: "Entry code",
					caption: "This code is shown once — it cannot be shown again. Revoke and mint to get a new one."
				}),
				/* @__PURE__ */ S(i, {
					value: y,
					label: "Chat link",
					caption: "Anyone who opens this link enters the gated route."
				}),
				/* @__PURE__ */ S("p", {
					style: Bu,
					children: g.expires_at === null ? "Never expires." : `Expires ${Iu(g.expires_at)}`
				}),
				/* @__PURE__ */ S("div", {
					style: {
						display: "flex",
						justifyContent: "flex-end"
					},
					children: /* @__PURE__ */ S(e, {
						type: "button",
						variant: "primary",
						onClick: r,
						children: "Done"
					})
				})
			]
		}) : /* @__PURE__ */ C("form", {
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
				v.mutate({
					label: n === "" ? null : n,
					expires_at: t
				});
			},
			style: Vu,
			children: [
				/* @__PURE__ */ S(c, {
					label: "Label",
					description: "Optional. A human tag to tell codes apart.",
					children: /* @__PURE__ */ S(ee, {
						value: u,
						placeholder: "e.g. newsletter",
						onChange: (e) => {
							d(e.target.value);
						}
					})
				}),
				/* @__PURE__ */ S(c, {
					label: "Expiry",
					description: "Optional. Leave blank for a code that never expires.",
					error: m ?? void 0,
					children: /* @__PURE__ */ S(ee, {
						type: "datetime-local",
						value: f,
						onChange: (e) => {
							p(e.target.value);
						}
					})
				}),
				v.isError ? /* @__PURE__ */ S(s, { message: re(v.error) }) : null,
				/* @__PURE__ */ C("div", {
					style: {
						display: "flex",
						justifyContent: "flex-end",
						gap: "var(--tai-space-3)"
					},
					children: [/* @__PURE__ */ S(e, {
						type: "button",
						onClick: r,
						disabled: v.isPending,
						children: "Cancel"
					}), /* @__PURE__ */ S(e, {
						type: "submit",
						variant: "primary",
						pending: v.isPending,
						pendingLabel: "Minting",
						children: "Mint code"
					})]
				})
			]
		})
	});
}
// studio-src/useEntryGate.ts
function Uu(e, t) {
	let n = ae(), r = Xc(), [i, a] = x(!1), [o, s] = x(null), c = fu({
		queryKey: Gc(t),
		queryFn: ({ signal: r }) => Rc(n.request, e, t, r)
	}), l = () => {
		r.invalidateQueries({ queryKey: Gc(t) });
	}, u = pu({
		mutationFn: (r) => zc(n.request, e, t, r),
		onSuccess: () => {
			a(!1), l();
		}
	});
	return {
		gate: c,
		toggleMutation: u,
		revokeMutation: pu({
			mutationFn: (r) => Vc(n.request, e, t, r),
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
var Wu = "Entry gate";
function Gu({ route: e }) {
	return /* @__PURE__ */ S(vu, {
		title: Wu,
		unavailable: "The web channel's routes are not mounted on this deployment, so its entry gate cannot be read or changed here. Load the web channel to manage entry codes.",
		children: (t) => /* @__PURE__ */ S(Ku, {
			base: t,
			identity: e.our_identity
		})
	});
}
function Ku({ base: t, identity: i }) {
	let [a, o] = x(!1), c = `${Ic(t)}/{identity}`, l = oe(c, "PUT"), u = oe(`${c}/codes`, "POST"), d = oe(`${c}/codes/{code_id}`, "DELETE"), { gate: m, toggleMutation: h, revokeMutation: g, onToggle: _, confirmEnable: v, setConfirmEnable: y, pendingRevoke: ee, setPendingRevoke: te } = Uu(t, i), ne;
	return ne = m.isPending ? /* @__PURE__ */ S(f, { height: 120 }) : m.isError ? /* @__PURE__ */ S(s, {
		message: re(m.error),
		onRetry: () => void m.refetch()
	}) : /* @__PURE__ */ C(p, { children: [
		/* @__PURE__ */ S(n, {
			label: "Require an entry code",
			checked: m.data.enabled,
			"aria-disabled": !l || h.isPending,
			onCheckedChange: _
		}),
		h.isError && !v ? /* @__PURE__ */ S(s, { message: re(h.error) }) : null,
		/* @__PURE__ */ S(Ru, {
			codes: m.data.codes,
			onRevoke: d ? (e) => {
				g.reset(), te(e);
			} : null
		})
	] }), /* @__PURE__ */ C(_u, {
		title: Wu,
		action: u ? /* @__PURE__ */ S(e, {
			variant: "primary",
			onClick: () => {
				o(!0);
			},
			children: "Mint entry code"
		}) : null,
		children: [
			ne,
			a ? /* @__PURE__ */ S(Hu, {
				base: t,
				identity: i,
				onClose: () => {
					o(!1);
				}
			}) : null,
			v ? /* @__PURE__ */ S(r, {
				title: "Turn on the entry gate",
				confirmLabel: "Turn on anyway",
				pendingLabel: "Turning on",
				confirmVariant: "primary",
				isPending: h.isPending,
				failure: {
					error: h.isError ? h.error : null,
					scope: "turn on entry gate"
				},
				onConfirm: () => {
					h.mutate(!0);
				},
				onClose: () => {
					h.reset(), y(!1);
				},
				children: /* @__PURE__ */ S("p", {
					style: { margin: 0 },
					children: "No live codes exist, so nobody can enter this route until you mint one. Turn the gate on anyway?"
				})
			}) : null,
			ee === null ? null : /* @__PURE__ */ S(r, {
				title: "Revoke entry code",
				confirmLabel: "Revoke code",
				pendingLabel: "Revoking",
				confirmVariant: "danger",
				isPending: g.isPending,
				failure: {
					error: g.isError ? g.error : null,
					scope: "revoke code"
				},
				onConfirm: () => {
					g.mutate(ee);
				},
				onClose: () => {
					te(null);
				},
				children: /* @__PURE__ */ S("p", {
					style: { margin: 0 },
					children: "Revoke this code? New visitors can no longer enter with it. Anyone already let in keeps chatting until their session lapses. A revoked code cannot be restored — mint a new one."
				})
			})
		]
	});
}
// studio-src/WebRoutePanel.tsx
function qu(e) {
	let t = Wc(), { state: n } = se();
	if (n.status !== "ready") throw Error("the web route panel rendered without a ready capability projection");
	let { projection: r } = n, i = (e) => ie(r) || ne(r, [e]), a = t === null || i(Ic(t)), o = t === null || i(Ec(t));
	return /* @__PURE__ */ C(p, { children: [a ? /* @__PURE__ */ S(Gu, { ...e }) : null, o ? /* @__PURE__ */ S(Fu, { ...e }) : null] });
}
// studio-src/index.tsx
function Ju(e) {
	let t = e.routeBase("web");
	Uc(t), e.registerRoutePanel({
		channel: "web",
		title: "Web chat",
		component: qu,
		...t === null ? {} : { requiredCapabilities: { routes: [Ic(t), Ec(t)] } }
	});
}
export { Ju as register };
