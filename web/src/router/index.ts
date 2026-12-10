import { createRouter, createWebHistory } from "vue-router";
import OverviewView from "@/views/OverviewView.vue";

export const routes = [{ path: "/", name: "overview", component: OverviewView }];

export function createAppRouter() {
  return createRouter({ history: createWebHistory(), routes });
}
