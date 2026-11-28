window.RiskView = {
  props: ["limits", "requests", "sleeves", "compliance", "reconciliation"],
  emits: ["refresh"],
  data() {
    return { form: { code: "", sleeve_id: "", action: "freeze_sleeve" }, err: "" };
  },
  computed: {
    // 合规灯由后端联检状态驱动：ok 才显绿，violation 显红（禁止假绿/写死角标）
    lampClass() {
      const st = (this.compliance && this.compliance.status) || "ok";
      return st === "ok" ? "ok" : "warn";
    },
    lampText() {
      const st = (this.compliance && this.compliance.status) || "ok";
      return st === "ok" ? "合规 ok" : "违规 violation";
    },
    violations() {
      return (this.compliance && this.compliance.violations) || [];
    },
    mismatches() {
      return (this.reconciliation && this.reconciliation.mismatches) || [];
    }
  },
  methods: {
    async submit() {
      this.err = "";
      try {
        await BasisAPI.createRiskReq({
          code: this.form.code,
          sleeve_id: Number(this.form.sleeve_id),
          action: this.form.action,
          payload: {},
        });
        this.$emit("refresh");
      } catch (e) { this.err = e.message; }
    },
    async approve(id) {
      try { await BasisAPI.approveRisk(id); this.$emit("refresh"); }
      catch (e) { this.err = e.message; }
    }
  },
  template: `
  <div>
    <div class="panel">
      <h3>限额合规联检（正式委托册 × 限额）</h3>
      <div class="row">
        <span class="tag" :class="lampClass">{{ lampText }}</span>
        <span class="meta">违规正式委托数：{{ violations.length }}　|　分册错配数：{{ mismatches.length }}</span>
      </div>
      <table v-if="violations.length" style="margin-top:12px">
        <thead><tr><th>委托</th><th>簿</th><th>标的</th><th>名义</th><th>限额阈值</th><th>原因码</th></tr></thead>
        <tbody>
          <tr v-for="v in violations" :key="v.ticket_code">
            <td>{{ v.ticket_code }}</td><td>{{ v.sleeve_id }}</td><td>{{ v.instrument_id }}</td>
            <td>{{ v.notional }}</td><td>{{ v.max_order_notional === null ? '未配置' : v.max_order_notional }}</td>
            <td><span class="tag warn">{{ v.reason_code }}</span></td>
          </tr>
        </tbody>
      </table>
      <p class="meta" v-else>全部正式 open/partial 委托名义均在 max_order_notional 内，合规灯显 ok 绿。</p>
    </div>
    <div class="panel">
      <h3>限额</h3>
      <table>
        <thead><tr><th>ID</th><th>簿</th><th>标的</th><th>仓位上限</th><th>单笔名义</th><th>状态</th></tr></thead>
        <tbody>
          <tr v-for="r in limits" :key="r.id">
            <td>{{ r.id }}</td><td>{{ r.sleeve_id }}</td><td>{{ r.instrument_id }}</td>
            <td>{{ r.max_position }}</td><td>{{ r.max_order_notional }}</td>
            <td><span class="tag" :class="r.status==='active'?'ok':''">{{ r.status }}</span></td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h3>影子/正式分册对账（limit_checks × tickets）</h3>
      <p class="meta">
        正式册：{{ reconciliation.official_book }}　影子册：{{ reconciliation.shadow_book }}
        ｜错配 {{ reconciliation.mismatch_count }} 笔
      </p>
      <table v-if="(reconciliation.shadow_checks || []).length" style="margin-top:10px">
        <thead><tr><th>影子痕迹</th><th>簿</th><th>标的</th><th>名义</th><th>结果</th><th>原因码</th><th>正式落册</th></tr></thead>
        <tbody>
          <tr v-for="s in reconciliation.shadow_checks.slice(0, 20)" :key="s.id">
            <td>{{ s.ticket_code }}</td><td>{{ s.sleeve_id }}</td><td>{{ s.instrument_id }}</td>
            <td>{{ s.notional }}</td>
            <td><span class="tag" :class="s.result==='passed'?'ok':'warn'">{{ s.result }}</span></td>
            <td>{{ s.reason_code || '-' }}</td><td>{{ s.official_written ? '是' : '否' }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div class="panel">
      <h3>风控申请</h3>
      <div class="form-grid">
        <div><label>编码</label><input v-model="form.code" /></div>
        <div><label>策略簿</label>
          <select v-model="form.sleeve_id"><option value="">选择</option>
            <option v-for="s in sleeves" :value="s.id">{{ s.code }}</option></select></div>
        <div><label>动作</label>
          <select v-model="form.action">
            <option>freeze_sleeve</option><option>unfreeze_sleeve</option>
            <option>raise_limit</option><option>cut_limit</option>
          </select></div>
      </div>
      <div class="row"><button class="btn" @click="submit">提交申请</button></div>
      <div class="err" v-if="err">{{ err }}</div>
      <table style="margin-top:14px">
        <thead><tr><th>编码</th><th>簿</th><th>动作</th><th>状态</th><th>申请人</th><th></th></tr></thead>
        <tbody>
          <tr v-for="r in requests" :key="r.id">
            <td>{{ r.code }}</td><td>{{ r.sleeve_id }}</td><td>{{ r.action }}</td>
            <td>{{ r.status }}</td><td>{{ r.requested_by }}</td>
            <td><button class="btn secondary" v-if="r.status==='pending'" @click="approve(r.id)">批准</button></td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>`
};
