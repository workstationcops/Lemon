import {SETUP_ANCHOR_KEY} from './types';
import type {MonthlyCloseStep, SetupSection} from './types';

export type CloseStepPlace =
  | {page: 'todo'}
  | {page: 'setup'; section: SetupSection}
  | {page: 'filing'; step: number}
  | {page: 'money'};

/** Where one step of closing the month is done. Setup opens at the right part. */
export function placeOfCloseStep(step: MonthlyCloseStep): CloseStepPlace {
  switch (step.action_target) {
    case 'todo':
      return {page: 'todo'};
    case 'setup_banking':
      window.sessionStorage.setItem(SETUP_ANCHOR_KEY, 'banking');
      return {page: 'setup', section: 'uploads'};
    case 'setup_marketplaces':
      window.sessionStorage.setItem(SETUP_ANCHOR_KEY, 'marketplaces');
      return {page: 'setup', section: 'uploads'};
    case 'setup_ca':
      return {page: 'setup', section: 'ca'};
    case 'filing_step2':
      return {page: 'filing', step: 1};
    case 'filing_step3':
      return {page: 'filing', step: 2};
    default:
      return {page: 'money'};
  }
}
