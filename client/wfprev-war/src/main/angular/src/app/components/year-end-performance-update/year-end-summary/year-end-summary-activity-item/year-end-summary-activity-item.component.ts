import { Component, Input } from '@angular/core';
import { ProjectFilesComponent } from 'src/app/components/edit-project/project-details/project-files/project-files.component';
import { ActivityStatus, YearEndActivityViewModel } from '../../../models';
import { StatusBadgeComponent } from '../../../shared/status-badge/status-badge.component';

@Component({
  selector: 'wfprev-year-end-summary-activity-item',
  imports: [StatusBadgeComponent, ProjectFilesComponent],
  templateUrl: './year-end-summary-activity-item.component.html',
  styleUrl: './year-end-summary-activity-item.component.scss',
  standalone: true
})
export class YearEndSummaryActivityItemComponent {
  @Input() activity!: YearEndActivityViewModel;
  @Input() fiscalGuid!: string;

  get statusBadgeType(): string | null {
    const code = this.activity.data.activityStatusCode?.activityStatusCode;
    switch (code) {
      case ActivityStatus.InProgress: return 'status-in-progress';
      case ActivityStatus.Deferred: return 'deferred-filled';
      case ActivityStatus.Cancelled: return 'cancelled';
      case ActivityStatus.Completed: return 'status-complete';
      default: return null;
    }
  }
}