/** 与 Python Action Planner 输出字段对齐的 e2e 动作类型 */

export type ActionExtra = {
  url?: string;
  mode?: string;
  unit?: string;
  text?: string;
  timeout_ms?: number;
  condition?: string;
  key?: string;
  count?: number | string;
  /** assert_count 比较符：eq（默认）| gte | lte | gt | lt */
  operator?: string;
  columns?: string[];
  inputs?: {
    file?: {
      ref?: string;
    };
  };
  file_ref?: string;
  ref?: string;
  [key: string]: unknown;
};

export type UiAction = {
  type: string;
  intent?: string;
  value?: string;
  selector?: string;
  extra?: ActionExtra;
};
