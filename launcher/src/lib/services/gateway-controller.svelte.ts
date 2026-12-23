// SPDX-License-Identifier: AGPL-3.0-or-later
//
// The model-gateway state and actions of the Services page, moved out of
// the page when it became a left-menu layout (GUI redesign 2026-12-04): the
// gateway now spans four sections (status and controls, details, VS Code
// panel, agents and routing guidance) that read one shared state. Every
// DECISION still lives in `$lib/api/model_gateway` (vitest-pinned); this
// class only holds the state the sections SHARE (the status, the busy flag,
// the VS Code target, the agent-delivery verdict) and sequences the calls
// exactly as the page did before. State only one section reads (the
// routing-guidance list, the freshness note) lives in that section.

import {
  DEFAULT_GATEWAY_MODEL,
  defaultModelError,
  gatewayIsConfigured,
  getModelGatewayStatus,
  inspectVSCodeTarget,
  listVSCodeTargets,
  pointPanelAtGateway,
  pointPanelPort,
  resetPanelToNative,
  type GatewayAgentsGate,
} from '$lib/api/model_gateway';
import type {
  ModelGatewayStatus,
  VSCodeInspection,
  VSCodeTarget,
  VSCodeWriteResult,
} from '$lib/types/model-gateway';

export class GatewayController {
  gw = $state<ModelGatewayStatus | null>(null);
  gwError = $state<string | null>(null);
  gwBusy = $state(false);
  gwCheck = $state<string | null>(null);

  vsTargets = $state<VSCodeTarget[]>([]);
  vsSelected = $state<string | null>(null);
  vsInspection = $state<VSCodeInspection | null>(null);
  vsResult = $state<VSCodeWriteResult | null>(null);
  // Default model: OFF. VCO adds the gateway's catalogue to the picker; the
  // model is the user's choice, made visibly, in the picker or here.
  //
  // v0.2.94: the entry is validated first-party-only. ANTHROPIC_MODEL is
  // what a RESTARTED Claude Code panel resumes on; the Python writer refuses
  // a vendor id independently, this is the inline error that stops the user
  // finding out after the write.
  setDefaultModel = $state(false);
  modelChoice = $state(DEFAULT_GATEWAY_MODEL);
  removeSlots = $state(false);
  modelError = $derived(this.setDefaultModel ? defaultModelError(this.modelChoice) : '');

  // v0.2.100 (AD-7): whether projects get the gateway agent definitions is
  // decided in Python (`vco_lib.module_gated_delivery`). Asked on mount and
  // after an action that can change it — not on the 5 s poll, because it
  // spawns a Python process.
  agentsGate = $state<GatewayAgentsGate | null>(null);
  agentsGateError = $state<string | null>(null);

  async refreshAgentsGate() {
    try {
      this.agentsGate = await gatewayIsConfigured();
      this.agentsGateError = null;
    } catch (e) {
      this.agentsGate = null;
      this.agentsGateError = String(e);
    }
  }

  async refreshGateway() {
    try {
      this.gw = await getModelGatewayStatus();
      this.gwError = null;
    } catch (e) {
      this.gwError = String(e);
    }
  }

  async refreshVSCodeTargets() {
    try {
      this.vsTargets = await listVSCodeTargets();
      if (!this.vsSelected && this.vsTargets.length > 0) {
        this.vsSelected = this.vsTargets[0].path;
      }
      await this.refreshInspection();
    } catch (e) {
      this.gwError = String(e);
    }
  }

  async refreshInspection() {
    if (!this.vsSelected) {
      this.vsInspection = null;
      return;
    }
    try {
      this.vsInspection = await inspectVSCodeTarget(this.vsSelected);
    } catch (e) {
      this.vsInspection = null;
      this.gwError = String(e);
    }
  }

  async gwAction(fn: () => Promise<unknown>) {
    this.gwBusy = true;
    this.gwError = null;
    try {
      await fn();
    } catch (e) {
      this.gwError = String(e);
    } finally {
      this.gwBusy = false;
      await this.refreshGateway();
    }
  }

  async doPointPanel() {
    const path = this.vsSelected;
    if (!path) return;
    if (this.modelError) return;
    await this.gwAction(async () => {
      this.vsResult = await pointPanelAtGateway({
        path,
        model: this.setDefaultModel ? this.modelChoice : null,
        removeSlotOverrides: this.removeSlots,
        // The port the status section is describing, when it has proof one
        // is live. Without it the Rust side re-resolves and can write a base
        // URL naming a different process (R1-1); null when nothing is
        // running keeps the pre-v0.2.94 resolution.
        port: pointPanelPort(this.gw),
      });
      await this.refreshInspection();
      await this.refreshAgentsGate();
    });
  }

  async doResetNative() {
    const path = this.vsSelected;
    if (!path) return;
    await this.gwAction(async () => {
      this.vsResult = await resetPanelToNative(path);
      await this.refreshInspection();
    });
  }
}
